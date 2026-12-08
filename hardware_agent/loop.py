"""Обмежений цикл від поточної репліки до перевіреної відповіді."""

import asyncio
import re
from dataclasses import asdict, dataclass, field
from datetime import date
from time import monotonic
from uuid import uuid4

from hardware_agent.answers import Answer, QueryMode, check_outcome, parse_answer
from hardware_agent.limits import ContractFailure, Limits, Meter, Stopped, TemporaryFailure
from hardware_agent.model import input_bound
from hardware_agent.revisions import revision_hints
from hardware_agent.session import Exchange, Session
from hardware_agent.tools.contracts import Evidence
from hardware_agent.tools.dispatch import ToolContext, Toolbox
from hardware_agent.trace import Trace
from hardware_rag.artifacts import canonical_json


@dataclass
class Turn:
    """Результат та перевірені дані поточного запиту, доступні оператору."""

    answer: Answer
    evidence: dict[str, Evidence]
    trace: dict
    reply_id: str = field(default_factory=lambda: uuid4().hex)
    as_of: date | None = None

    def lines(self) -> list[str]:
        """Рендерить твердження та дозволені URL без генерації нових цитат."""
        lines = [self.answer.message] if self.answer.message else []
        labels = {}
        for selection in self.answer.revisions:
            labels[selection.current_chunk_id] = "Чинна редакція"
            for chunk_id in selection.comparison_chunk_ids:
                effective = self.evidence[chunk_id].source.effective_from
                labels[chunk_id] = ("Майбутня редакція" if self.as_of and effective > self.as_of.isoformat()
                                    else "Попередня редакція")
        if any(selection.comparison_chunk_ids for selection in self.answer.revisions):
            lines.append("Редакції відрізняються за датою набрання чинності.")
        ids = []
        for claim in self.answer.claims:
            label = next((labels[key] for key in claim.chunk_ids if key in labels), None)
            text = claim.render()
            if label:
                text = f"{label} — {text}"
            lines.append(f"{text} [{', '.join(claim.chunk_ids)}]")
            ids.extend(claim.chunk_ids)
        for chunk_id in dict.fromkeys(ids):
            hit = self.evidence[chunk_id]
            suffix = (f" (стор. {hit.page_start})" if hit.page_start else "")
            lines.append(f"[{chunk_id}] {hit.source.title} — {hit.source.url}{suffix}")
        return lines


class Agent:
    """Координує рішення однієї моделі та схвалені вузькі інструменти."""

    def __init__(self, model, toolbox: Toolbox, prompt: tuple, versions: dict, mask, *, prepare_messages=None):
        """Приймає адаптери профілю та необов’язкову перевірку повідомлень до моделі."""
        self.model, self.toolbox, self.mask = model, toolbox, mask
        self.prepare_messages = prepare_messages
        self.system, self.tools, self.prompt_version = prompt
        self.versions = {**versions, "prompt": self.prompt_version, "model": model.name,
                         "feedback_target": "explicit-reply-id"}

    async def ask(self, question: str, session: Session, limits: Limits, as_of: date,
                  *, mode: QueryMode = "dialogue", trace: Trace | None = None, meter: Meter | None = None) -> Turn:
        """Веде запит з наданим або власним лічильником і трасуванням."""
        meter = meter if meter is not None else Meter(limits)
        versions = {**self.versions, "as_of": as_of.isoformat(), "limits": asdict(limits), "mode": mode}
        trace = trace if trace is not None else Trace({})
        trace.versions.update(versions)
        words = question.split(maxsplit=2)
        feedback_intent = words[:1] == ["/feedback"]
        feedback_reply = None
        if feedback_intent and len(words) == 3 and re.fullmatch(r"[0-9a-f]{32}", words[1]):
            feedback_reply = words[1]
        context = ToolContext(meter, trace, session, as_of, feedback_intent, feedback_reply)
        evidence = {}
        reason = "complete"
        try:
            if feedback_intent and feedback_reply is None:
                trace.emit("feedback_blocked", code="feedback_reply_required")
                answer = Answer(status="clarify", message="Вкажіть ID відповіді та оцінку або текст виправлення.")
            else:
                messages = self._messages(question, context, mode)
                answer = await self._run(messages, evidence, context, mode)
        except (Stopped, ContractFailure) as stop:
            reason = str(stop)
            if reason == "access_denied":
                answer = Answer(status="not_found", message="Це джерело недоступне в поточному профілі.")
            else:
                answer = partial_answer(evidence)
        citation_ids = list(dict.fromkeys(chunk_id for claim in answer.claims for chunk_id in claim.chunk_ids))
        trace.emit("stop", reason=reason, steps=meter.steps, model_attempts=meter.model_attempts,
                   tokens_reported=meter.reported_tokens, tokens_charged=meter.used_tokens,
                   tokens_remaining=max(0, meter.limits.tokens - meter.used_tokens),
                   usage_unknown=meter.usage_unknown, citation_ids=citation_ids)
        turn = Turn(answer, evidence, trace.record(), as_of=as_of)
        if not context.feedback_intent:
            session.remember(Exchange(turn.reply_id, self.mask(question), "\n".join(turn.lines())))
        return turn

    def _messages(self, question: str, context: ToolContext, mode: QueryMode) -> list[dict]:
        """Позначає історію й відгук як дані та фіксує дату поточного запиту."""
        store = self.toolbox.store
        data = {"as_of": context.as_of.isoformat(), "history_untrusted": context.session.context(),
                "feedback_untrusted": store.context(context.session.id) if store is not None else []}
        return [{"role": "system", "content": self.system + f"\nРежим поточного запиту — {mode}."},
                {"role": "user", "content": canonical_json(data)},
                {"role": "user", "content": question}]

    async def _run(self, messages: list[dict], evidence: dict[str, Evidence], ctx: ToolContext,
                   mode: QueryMode) -> Answer:
        """Приймає одне рішення за крок і пов'язує tool message із його ID."""
        seen_calls = set()
        corrections = 0
        while True:
            decision = await self._call_model(messages, ctx)
            if decision.error:
                raise ContractFailure(decision.error)
            if decision.call:
                call = decision.call
                if call.id in seen_calls:
                    raise ContractFailure("duplicate_call_id")
                seen_calls.add(call.id)
                output = await self.toolbox.execute(call, ctx)
                if call.name == "get_source_metadata" and output.payload["status"] == "access_denied":
                    raise Stopped("access_denied")
                evidence.update((item.chunk_id, item) for item in output.evidence)
                payload = output.payload
                if "untrusted_hits" in payload:
                    payload["revisions"] = revision_hints(list(evidence.values()), ctx.as_of)
                messages.extend([call.as_message(), {"role": "tool", "tool_call_id": call.id,
                                                      "content": canonical_json(payload)}])
                continue
            try:
                answer = parse_answer(decision.content or "", evidence, self.mask)
                return check_outcome(answer, messages, evidence, ctx.as_of, ctx.feedback_intent, mode=mode)
            except ContractFailure as error:
                ctx.trace.emit("answer_error", code=str(error))
                if corrections:
                    raise
                corrections += 1
                messages.append({"role": "user", "content": _correction(str(error))})

    async def _call_model(self, messages: list[dict], ctx: ToolContext):
        """Резервує токени до мережі й обліковує безпечні повтори."""
        meter, trace = ctx.meter, ctx.trace
        retries = min(meter.limits.retries, 1)
        outbound = messages if self.prepare_messages is None else self.prepare_messages(messages, trace)
        for attempt in range(retries + 1):
            timeout = meter.step()
            reserve = meter.reserve(input_bound(outbound, self.tools))
            trace.emit("model_attempt", step=meter.steps, attempt=attempt + 1, reserve=reserve,
                       timeout_seconds=round(timeout, 3))
            started = monotonic()
            try:
                decision = await asyncio.wait_for(
                    self.model.decide(outbound, self.tools, timeout, meter.limits.output_tokens), timeout)
            except asyncio.CancelledError:
                meter.settle(reserve, None)
                trace.emit("model_error", code="cancelled", usage="unknown", duration_ms=(monotonic() - started) * 1000)
                raise
            except (TimeoutError, TemporaryFailure) as error:
                meter.settle(reserve, None)
                code = "timeout" if isinstance(error, TimeoutError) else str(error)
                trace.emit("model_error", code=code, usage="unknown", duration_ms=(monotonic() - started) * 1000)
                if attempt == retries:
                    raise ContractFailure("model_unavailable") from None
                await meter.pause(attempt)
            except ContractFailure as error:
                meter.settle(reserve, None)
                trace.emit("model_error", code=str(error), usage="unknown", duration_ms=(monotonic() - started) * 1000)
                raise
            else:
                meter.settle(reserve, None if decision.error and decision.usage == 0 else decision.usage)
                duration_ms = (monotonic() - started) * 1000
                if decision.error:
                    trace.emit("model_error", code=decision.error, finish_reason=decision.finish_reason,
                               tokens=decision.usage, duration_ms=duration_ms, ttft_ms=decision.ttft_ms,
                               decision="retry" if decision.retryable and attempt < retries else "error")
                    if decision.retryable and attempt < retries:
                        await meter.pause(attempt)
                        continue
                trace.emit("model_result", actual_model=decision.model, tokens=decision.usage,
                           decision="tool" if decision.call else "error" if decision.error else "final",
                           dropped_calls=decision.dropped_calls, finish_reason=decision.finish_reason,
                           ttft_ms=decision.ttft_ms, duration_ms=duration_ms, input_tokens=decision.input_tokens,
                           output_tokens=decision.output_tokens)
                return decision
        raise AssertionError("Цикл повторів моделі не повернув рішення")


def partial_answer(evidence: dict[str, Evidence]) -> Answer:
    """Повертає короткі отримані витяги або пояснює відсутність доказів."""
    from hardware_agent.answers import Claim

    if not evidence:
        return Answer(status="unavailable", message="Запит зупинено. Підтверджених уривків немає.")
    return Answer(status="answer", claims=[
        Claim(text=f"Отриманий витяг: {item.text[:350]}", chunk_ids=[item.chunk_id])
        for item in list(evidence.values())[:3]
    ])


def _correction(code: str) -> str:
    """Повертає службову підказку для одного виправлення рішення."""
    instructions = {
        "read_required": "Перед висновком про корпус спочатку зроби потрібний виклик читання.",
        "direct_after_tool": "Заверши запитані виклики. Потім поверни answer, not_found, clarify або unavailable.",
        "corpus_evidence_required": "У режимі corpus зроби потрібне читання або поверни clarify. Статус direct відхилено.",
        "feedback_outcome_required": "Виклич submit_feedback за повних параметрів або поверни clarify. Статус direct потребує результату запису.",
        "tool_error_required": "Технічний збій інструмента ще не зафіксовано. Зроби потрібний виклик або уточни параметр.",
        "revision_selection_required": "Додай revisions із чинним і порівнюваними ID за підказкою результату.",
        "invalid_revision_selection": "Звір revisions із підказкою пошуку. Дай окремий fact і цитату для кожної редакції.",
        "unseen_citation": "Цитуй лише видані в цій репліці ID. Якщо потрібні докази, виклич інструмент. "
                           "Факти про сам діалог і статус відгуку допускають direct без цитат.",
    }
    return instructions.get(code, "Поверни фінальний JSON за описаною схемою.")
