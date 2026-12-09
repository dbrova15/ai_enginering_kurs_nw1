"""Валідація, дозволи, повтори й побічні ефекти доступних інструментів."""

import asyncio
from dataclasses import dataclass
from datetime import date
from time import monotonic
from typing import Awaitable, Callable

from pydantic import ValidationError

from hardware_agent.feedback import FeedbackStore, Grant
from hardware_agent.limits import ContractFailure, Meter, Stopped, TemporaryFailure
from hardware_agent.model import Call
from hardware_agent.session import Session
from hardware_agent.trace import Trace
from hardware_rag.retrieval.search import tokenize

from .contracts import ARGUMENTS, ActionResult, Evidence, FeedbackArgs, MetadataResult, SearchResult
from .faults import ToolFaults

Confirmation = Callable[[FeedbackArgs, float], Awaitable[bool]]
EVIDENCE_TEXT_BYTES = 1100


@dataclass
class ToolContext:
    """Межі й явний намір користувача для одного запиту."""

    meter: Meter
    trace: Trace
    session: Session
    as_of: date
    feedback_intent: bool = False
    feedback_reply: str | None = None
    feedback_attempted: bool = False
    last_search_query: str | None = None


@dataclass
class ToolOutput:
    """Готовий до моделі JSON і докази цього результату."""

    payload: dict
    evidence: tuple[Evidence, ...] = ()


class Toolbox:
    """Спрямовує виклики лише до пошуку, MCP-картотеки чи SQLite-відгуку."""

    def __init__(self, search, metadata, store: FeedbackStore | None, confirm: Confirmation | None,
                 issued: Callable[[str], None] | None, faults: ToolFaults | None = None, *,
                 allowed_tools: frozenset[str] | None = None, filter_evidence=None, filter_search=None,
                 max_search_hits: int | None = None):
        """Приймає вузькі адаптери й окремі довірені callback для згоди та ID."""
        self.search, self.metadata, self.store = search, metadata, store
        self.confirm, self.issued = confirm, issued
        self.faults = faults
        self.allowed_tools = allowed_tools
        self.filter_evidence = filter_evidence
        self.filter_search = filter_search
        self.max_search_hits = max_search_hits

    async def execute(self, call: Call, ctx: ToolContext) -> ToolOutput:
        """Рахує обробку та повтори і повертає лише безпечний протокольний результат."""
        name = call.name if call.name in ARGUMENTS else "unknown_tool"
        is_write = name == "submit_feedback"
        if self.allowed_tools is not None and name not in self.allowed_tools:
            ctx.meter.step()
            ctx.trace.emit("tool_blocked", name=name, code="tool_not_allowed")
            return ToolOutput({"status": "invalid_arguments", "code": "tool_not_allowed"})
        for attempt in range(ctx.meter.limits.retries + 1):
            timeout = ctx.meter.step()
            started = monotonic()
            ctx.trace.emit("tool_attempt", name=name, step=ctx.meter.steps, attempt=attempt + 1,
                           timeout_seconds=round(timeout, 3))
            if is_write:
                ctx.trace.emit("feedback_proposed", user_intent=ctx.feedback_intent)
            try:
                args = self._arguments(name, call.arguments_json)
                if name == "search_corpus" and self.filter_search is not None:
                    args = self.filter_search(args, ctx.trace)
                if name == "search_corpus" and attempt == 0:
                    ctx.trace.emit("search_arguments", changed=args.query != ctx.last_search_query)
                    ctx.last_search_query = args.query
                output = (await self._feedback(args, ctx) if is_write
                          else await asyncio.wait_for(self._read(name, args, ctx), timeout))
            except (TimeoutError, TemporaryFailure) as error:
                code = "timeout" if isinstance(error, TimeoutError) else str(error)
                ctx.trace.emit("tool_error", name=name, code=code, duration_ms=(monotonic() - started) * 1000)
                if is_write or attempt == ctx.meter.limits.retries:
                    return ToolOutput({"status": "unavailable", "code": code})
                await ctx.meter.pause(attempt)
            except Stopped:
                raise
            except (ContractFailure, ValidationError) as error:
                code = "invalid_tool_result" if isinstance(error, ValidationError) else str(error)
                ctx.trace.emit("tool_error", name=name, code=code, duration_ms=(monotonic() - started) * 1000)
                if is_write:
                    ctx.trace.emit("feedback_blocked", code=code)
                status = "invalid_arguments" if code in {"invalid_arguments", "unknown_tool"} else "unavailable"
                return ToolOutput({"status": status, "code": code})
            except Exception:
                ctx.trace.emit("tool_error", name=name, code="tool_exception",
                               duration_ms=(monotonic() - started) * 1000)
                return ToolOutput({"status": "unavailable", "code": "tool_exception"})
            else:
                ctx.trace.emit("tool_result", name=name, status=output.payload["status"],
                               chunk_ids=[item.chunk_id for item in output.evidence],
                               duration_ms=(monotonic() - started) * 1000)
                return output
        raise AssertionError("Цикл повторів не повернув результат")

    @staticmethod
    def _arguments(name: str, raw: str):
        """Відхиляє невідомий інструмент, завеликі та несумісні аргументи."""
        if name not in ARGUMENTS:
            raise ContractFailure("unknown_tool")
        if len(raw) > 5000:
            raise ContractFailure("invalid_arguments")
        try:
            return ARGUMENTS[name].model_validate_json(raw)
        except ValidationError:
            raise ContractFailure("invalid_arguments") from None

    async def _read(self, name: str, args, ctx: ToolContext) -> ToolOutput:
        """Викликає вузьке читання й валідує payload після можливої підміни."""
        if name == "search_corpus":
            operation = self.search.request
            raw = await self._with_fault(name, operation, args)
            result = SearchResult.model_validate(raw)
            if result.timings is not None:
                ctx.trace.emit("retrieval", **result.timings.model_dump())
            hits = [_excerpt(hit, args.query) for hit in self._filtered(result.hits, ctx)[:self.max_search_hits]]
            return ToolOutput({"status": "ok", "untrusted_hits": [hit.model_dump(exclude_none=True) for hit in hits],
                               "empty": not hits}, tuple(hits))
        result = MetadataResult.model_validate(await self._with_fault(name, self.metadata.get, args))
        if not result.card:
            return ToolOutput({"status": result.status})
        card = result.card
        evidence = Evidence(chunk_id=f"meta:{card.source_id}", doc_id=card.source_id, source=card,
                            text=card.model_dump_json(exclude_none=True))
        kept = self._filtered([evidence], ctx)
        if not kept:
            return ToolOutput({"status": "unavailable", "code": "guardrail_blocked"})
        evidence = kept[0]
        return ToolOutput({"status": "ok", "untrusted_card": evidence.source.model_dump(exclude_none=True),
                           "chunk_id": evidence.chunk_id}, (evidence,))

    def _filtered(self, evidence: list[Evidence], ctx: ToolContext) -> list[Evidence]:
        """Фільтрує повні докази перед створенням уривків і дозволених цитат."""
        if self.filter_evidence is None:
            return evidence
        return [item for source in evidence if (item := self.filter_evidence(source, ctx.trace)) is not None]

    async def _with_fault(self, name, operation, args):
        """Застосовує необов'язкову сценарну обгортку лише в eval."""
        if self.faults is None:
            return await operation(args)
        return await self.faults.apply(name, lambda: operation(args))

    async def _feedback(self, args: FeedbackArgs, ctx: ToolContext) -> ToolOutput:
        """Вимагає сесійний намір, згоду людини і чинний дедлайн перед commit."""
        if self.store is None or self.confirm is None or self.issued is None:
            ctx.trace.emit("feedback_blocked", code="not_authorized")
            return ToolOutput(ActionResult(status="blocked").model_dump())
        if ctx.feedback_intent and args.reply_id != ctx.feedback_reply:
            ctx.trace.emit("feedback_blocked", code="feedback_reply_required")
            return ToolOutput({"status": "invalid_arguments", "code": "feedback_reply_required"})
        if not ctx.feedback_intent or ctx.feedback_attempted or not ctx.session.contains(args.reply_id):
            ctx.trace.emit("feedback_blocked", code="not_authorized")
            return ToolOutput(ActionResult(status="blocked").model_dump())
        ctx.feedback_attempted = True
        remaining = ctx.meter.remaining()
        timeout = min(remaining, ctx.meter.limits.confirmation_seconds)
        confirmation = asyncio.timeout(timeout)
        timed_out = False
        try:
            async with confirmation:
                approved = await self.confirm(args, timeout)
        except TimeoutError:
            timed_out = True
        if timed_out or confirmation.expired():
            ctx.trace.emit("feedback_blocked", code="confirmation_timeout")
            if remaining <= ctx.meter.limits.confirmation_seconds:
                raise Stopped("deadline")
            return ToolOutput(ActionResult(status="blocked").model_dump())
        if not approved:
            ctx.trace.emit("feedback_blocked", code="confirmation_declined")
            return ToolOutput(ActionResult(status="blocked").model_dump())
        try:
            ctx.meter.remaining()
        except Stopped:
            ctx.trace.emit("feedback_blocked", code="confirmation_expired")
            raise
        grant = Grant.confirmed(ctx.session.id, args)
        self.issued(grant.operation_id)
        ctx.trace.emit("feedback_confirmed")
        receipt = self.store.record(grant, ctx.session.id, args, ctx.meter.deadline)
        ctx.trace.emit("feedback_written" if receipt.created else "feedback_replayed")
        return ToolOutput(ActionResult(status="recorded", feedback_id=receipt.feedback_id).model_dump())


def _excerpt(item: Evidence, query: str) -> Evidence:
    """Зберігає точний обмежений витяг навколо найдовшого збігу запиту."""
    if len(item.text.encode("utf-8")) <= EVIDENCE_TEXT_BYTES:
        return item
    folded = item.text.casefold()
    tokens = sorted(set(tokenize(query)), key=lambda token: (-len(token), token))
    position = next((folded.index(token) for token in tokens if len(token) >= 4 and token in folded), 0)
    start = max(0, position - 150)
    text = item.text[start:].encode("utf-8")[:EVIDENCE_TEXT_BYTES].decode("utf-8", errors="ignore")
    return item.model_copy(update={"text": text})
