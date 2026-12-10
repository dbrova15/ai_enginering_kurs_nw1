"""Спільний час життя ресурсів і виконання запитів до агента ДЗ3."""

import asyncio
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from time import monotonic

from redis.asyncio import Redis
from redis.exceptions import RedisError

from hardware_agent.answer_repair import AnswerRepair
from hardware_agent.cli import CONTRACT_DIRECTORY, PROMPT_DIRECTORY
from hardware_agent.answers import Answer
from hardware_agent.corpus import load_profile
from hardware_agent.limits import Limits, Meter
from hardware_agent.loop import Agent, Turn
from hardware_agent.mcp_client import MetadataClient
from hardware_agent.model import LocalModel
from hardware_agent.session import Session
from hardware_agent.tools.contracts import load_prompts
from hardware_agent.tools.dispatch import Toolbox
from hardware_agent.tools.retrieval import checked_catalog, index_manifest, paths_for
from hardware_agent.tools.worker import SearchWorker
from hardware_agent.trace import Trace
from hardware_rag.artifacts import digest, text_digest

from .admission import Admission, Reservation
from .cache import AnswerCache
from .config import Settings
from .contracts import AnswerBody, ApiFailure, AskResponse, Citation, HistoryExchange
from .conversation import conversation_prompt, conversation_repair, conversation_session, conversation_tools
from .guardrails import (BlockedInput, CheckedText, check_question, filtered_evidence, filtered_search,
                         mask_payload, mask_text, prepared_messages)
from .jobs import Jobs
from .observability import Observability
from .providers import cloud_models
from .telegram_alerts import TelegramAlerts


READ_TOOLS = frozenset({"search_corpus", "get_source_metadata"})
GUARD_VERSION = 2
COMPACT_ANSWER_GUIDANCE = (
    "Фінальний JSON має бути коротким. Для простого питання достатньо одного твердження з одним доказом. "
    "Для кількох фактів або редакцій залиш тільки твердження, потрібні для відповіді й дотримання правил цитування. "
    "Заповнюй лише обов’язкові поля та поля з фактичними значеннями. Числові факти подавай через fact.value "
    "і fact.unit, без дублювання пояснення у text."
)


@dataclass
class Execution:
    """Перевірене питання і попередньо узгоджений бюджет або відповідь із кешу."""

    question: CheckedText
    cache_key: str | None
    cached: AnswerBody | None
    lease: Reservation | None
    started: bool = False
    session: Session | None = None
    browser: bool = False
    repair: AnswerRepair | None = None


class SerializedSearch:
    """Серіалізує повний обмін з одним локальним retrieval-процесом."""

    def __init__(self, worker: SearchWorker):
        """Утримує спільний воркер з локальним індексом та асинхронне блокування."""
        self.worker = worker
        self.lock = asyncio.Lock()

    async def request(self, args) -> dict:
        """Утримує блокування до отримання відповіді або збирання скасованого воркера."""
        async with self.lock:
            return await self.worker.request(args)

    async def close(self) -> None:
        """Закриває процес пошуку поза циклом обробки HTTP."""
        async with self.lock:
            await asyncio.to_thread(self.worker.close)


class Runtime:
    """Поєднує спільні ресурси зі станом, створеним для окремого виконання."""

    def __init__(self, settings: Settings, redis: Redis, model, toolbox: Toolbox, prompt: tuple,
                 identity: dict, protected_mask, *, limits: Limits | None = None,
                 search: SerializedSearch | None = None, providers: dict | None = None,
                 pdf_variants: frozenset[str] = frozenset()):
        """Збирає спільні залежності та дає тестам використовувати локальні адаптери."""
        self.settings, self.redis, self.model = settings, redis, model
        self.models = {"ollama": model, **(providers or {})}
        self.pdf_variants = pdf_variants
        self.toolbox, self.prompt, self.identity = toolbox, prompt, identity
        self.protected_mask, self.search = protected_mask, search
        self.limits = limits or Limits()
        self.admission, self.cache, self.jobs = Admission(redis, settings), AnswerCache(redis, settings), Jobs(redis, settings)
        self.telegram = (TelegramAlerts(settings.telegram_api, settings.telegram_chat_id)
                         if settings.telegram_api and settings.telegram_chat_id else None)
        self.obs = Observability(notify=self.telegram.schedule if self.telegram else None)
        self.slots = asyncio.Semaphore(settings.max_active)

    async def close(self) -> None:
        """Знімає мітки задач перед закриттям Redis і звільняє процес пошуку та клієнтів."""
        try:
            await self.jobs.close()
        finally:
            resources = [self.redis.aclose(), *(model.close() for model in self.models.values())]
            if self.search is not None:
                resources.append(self.search.close())
            if self.telegram is not None:
                resources.append(self.telegram.close())
            await asyncio.gather(*resources)

    def check(self, question: str, trace: Trace) -> CheckedText:
        """Перевіряє недовірений ввід до його передачі моделі або задачі."""
        started = monotonic()
        try:
            checked = check_question(question)
        except BlockedInput:
            trace.emit("guard_block", location="input")
            raise ApiFailure(400, "input_blocked", "Запит містить заборонену інструкцію.") from None
        finally:
            trace.emit("guardrail", location="input", duration_ms=(monotonic() - started) * 1000)
        cleaned = self.protected_mask(checked.text)
        checked = CheckedText(cleaned, checked.masked or cleaned != checked.text)
        if checked.masked:
            trace.emit("guard_mask", location="input")
        return checked

    async def prepare(self, owner: str, question: CheckedText, model, trace: Trace,
                      *, history: list[HistoryExchange] | None = None, browser: bool = False,
                      repair: AnswerRepair | None = None) -> Execution:
        """Готує ізольований контекст, політику відповіді й резерв або бере відповідь з кешу."""
        as_of = self.settings.as_of or datetime.now(UTC).date()
        trace.versions["as_of"] = as_of.isoformat()
        provider = getattr(model, "provider", "ollama")
        endpoint = ({"host": self.settings.ollama_host, "port": self.settings.ollama_port}
                    if provider == "ollama" else {"endpoint": model.base_url})
        trace.versions["provider"] = provider
        trace.emit("provider", provider=provider, requested_model=model.name)
        identity = {**self.identity, "provider": provider, **endpoint, "model": model.name, "guardrails": GUARD_VERSION,
                    "date": as_of.isoformat(), "limits": asdict(self.limits), "prompt": self.prompt[2]}
        if browser:
            identity["prompt"] = conversation_prompt(self.prompt, None, browser=True)[2]
            repair = conversation_repair(provider)
        elif repair is not None:
            identity["answer_repair"] = digest(asdict(repair))
        key = None if history else self.cache.key(owner, question.text, identity)
        cached = None if key is None or question.masked else await self.cache.get(key)
        if cached and cached.answer.status == "answer" and not cached.partial:
            trace.emit("cache_hit")
            return Execution(question, key, cached, None)
        trace.emit("cache_miss")
        session = conversation_session(history, self.protected_mask) if history else None
        if session is not None:
            trace.emit("history", history_count=len(session.exchanges))
        lease = await self.admission.reserve(owner, trace.run_id, self.limits.tokens)
        return Execution(question, key, None, lease, session=session, browser=browser, repair=repair)

    async def execute(self, prepared: Execution, model, trace: Trace) -> AskResponse:
        """Виконує запит, валідує відповідь і уточнює резерв також при скасуванні."""
        if prepared.cached is not None:
            trace.emit("response", status=prepared.cached.answer.status)
            return AskResponse(**prepared.cached.model_dump(), trace_id=trace.run_id, cached=True)
        prepared.started = True
        meter = Meter(self.limits)
        try:
            turn = await self._run_agent(prepared, model, trace, meter)
            body = _answer_body(turn, trace, browser=prepared.browser)
            cache_allowed = not prepared.question.masked and not any(
                event["event"] in {"guard_mask", "guard_block", "tool_blocked"} for event in trace.events
            )
            if cache_allowed and prepared.cache_key is not None:
                try:
                    await self.cache.put(prepared.cache_key, body)
                except RedisError:
                    trace.emit("cache_error", code="state_unavailable")
            trace.emit("response", status=body.answer.status)
            return AskResponse(**body.model_dump(), trace_id=trace.run_id)
        finally:
            if prepared.lease is not None:
                await self._settle(prepared.lease, meter, trace)

    async def refund_unstarted(self, prepared: Execution, trace: Trace) -> None:
        """Повертає весь резерв, якщо виконання не почалось."""
        if prepared.lease is not None and not prepared.started:
            await self._settle(prepared.lease, None, trace)

    async def _run_agent(self, prepared: Execution, model, trace: Trace, meter: Meter) -> Turn:
        """Враховує очікування у дедлайні та використовує ізольовану пам’ять запиту."""
        start_wait = monotonic()
        if self.slots.locked() and self.obs.waiting >= self.settings.max_waiting:
            trace.emit("queue_rejected", reason="queue_full")
            raise ApiFailure(503, "request_deadline", "Черга заповнена. Спробуйте пізніше.")
        self.obs.waiting += 1
        try:
            async with asyncio.timeout(min(meter.remaining(), self.settings.queue_timeout_seconds)):
                await self.slots.acquire()
        except TimeoutError:
            trace.emit("queue_rejected", reason="queue_timeout")
            raise ApiFailure(503, "request_deadline", "Час очікування вичерпано. Спробуйте пізніше.") from None
        finally:
            self.obs.waiting -= 1
        self.obs.active += 1
        try:
            trace.emit("execution", wait_ms=(monotonic() - start_wait) * 1000)
            as_of = datetime.fromisoformat(trace.versions["as_of"]).date()

            def mask_answer(text: str) -> str:
                """Фіксує маскування під час розбору відповіді агентом."""
                clean = mask_text(self.protected_mask(text))
                if clean != text:
                    trace.emit("guard_mask", location="output")
                return clean

            session = prepared.session or Session()
            toolbox = conversation_tools(self.toolbox, prepared.question.text, session, browser=prepared.browser,
                                         pdf_variants=self.pdf_variants)
            prompt = conversation_prompt(self.prompt, session, browser=prepared.browser)
            agent = Agent(model, toolbox, prompt, self.identity,
                          mask_answer, prepare_messages=prepared_messages, repair=prepared.repair)
            return await agent.ask(prepared.question.text, session, self.limits, as_of, mode="corpus",
                                   trace=trace, meter=meter)
        finally:
            self.obs.active -= 1
            self.slots.release()

    async def _settle(self, lease: Reservation, meter: Meter | None, trace: Trace) -> None:
        """Повертає невикористані токени або весь резерв за відсутності виклику."""
        used = meter.used_tokens if meter is not None else 0
        try:
            await self.admission.settle(lease, used)
        except RedisError:
            used = lease.ceiling
            trace.emit("settlement_error", code="state_unavailable")
        trace.emit("budget", budget_reserved=lease.ceiling, budget_used=used,
                   tokens_reported=meter.reported_tokens if meter is not None else 0,
                   usage_unknown=meter.usage_unknown if meter is not None else 0)


def _answer_body(turn: Turn, trace: Trace, *, browser: bool = False) -> AnswerBody:
    """Формує відповідь із дозволеними цитатами та стан браузерного збою."""
    started = monotonic()
    reason = next((event["reason"] for event in reversed(trace.events) if event["event"] == "stop"), "complete")
    latest_model = next((event for event in reversed(trace.events)
                         if event["event"] in {"model_result", "model_error"}), {})
    model_code = latest_model.get("code", "")
    provider_error = model_code in {"timeout", "429", "model_unreachable"} or (
        model_code.isdecimal() and 500 <= int(model_code) <= 599
    )
    if reason in {"model_unavailable", "model_unreachable", "model_http_error"} or reason != "complete" and provider_error:
        raise ApiFailure(503, "provider_unavailable", "Локальна модель тимчасово недоступна. Спробуйте пізніше.")
    partial = reason not in {"complete", "access_denied"}
    answer = turn.answer
    if browser and partial:
        answer = Answer(status="unavailable", message="Не вдалося сформувати відповідь за джерелами. Спробуйте повторити запит.")
    cited = dict.fromkeys(chunk_id for claim in answer.claims for chunk_id in claim.chunk_ids)
    cards = [turn.evidence[chunk_id] for chunk_id in cited]
    body = AnswerBody(answer=answer, partial=partial,
                      citations=[Citation(chunk_id=card.chunk_id, title=card.source.title, url=card.source.url,
                                          page=card.page_start) for card in cards])
    data = body.model_dump()
    checked = mask_payload(data)
    if checked != data:
        trace.emit("guard_mask", location="output")
    trace.emit("guardrail", location="output", duration_ms=(monotonic() - started) * 1000)
    return AnswerBody.model_validate(checked)


async def build_runtime(settings: Settings) -> Runtime:
    """Перевіряє профіль та відкриває єдині клієнти Redis і локального Ollama."""
    profile = await asyncio.to_thread(load_profile, settings.profile)
    await asyncio.to_thread(checked_catalog, profile)
    corpus = await asyncio.to_thread(index_manifest, profile)
    rag, _ = paths_for(profile)
    system, tools, versions = load_prompts(PROMPT_DIRECTORY, CONTRACT_DIRECTORY)
    if settings.compact_answer:
        system = system + "\n\n" + COMPACT_ANSWER_GUIDANCE
        versions = {**versions, "system_sha256": text_digest(system)}
    tools = [tool for tool in tools if tool["function"]["name"] in READ_TOOLS]
    prompt = (system, tools, {**versions, "tools_sha256": digest(tools)})
    search = SerializedSearch(SearchWorker(settings.profile, measured=True))
    toolbox = Toolbox(search, MetadataClient(profile), None, None, None, allowed_tools=READ_TOOLS,
                      filter_evidence=filtered_evidence, filter_search=filtered_search)
    redis = Redis.from_url(settings.redis_url.get_secret_value(), socket_connect_timeout=2, socket_timeout=2)
    model = LocalModel(settings.ollama_model, settings.ollama_port, host=settings.ollama_host, streaming=True)
    identity = {**profile.identity, "profile_id": profile.id, "index": digest({"corpus": corpus, "retrieval": rag.model_dump(mode="json")})}
    pdf_variants = frozenset(alias.document_family.lower() for chunk in profile.chunks for alias in chunk.aliases
                             if alias.format == "pdf" and alias.document_family)
    return Runtime(settings, redis, model, toolbox, prompt, identity, profile.mask, search=search,
                   providers=cloud_models(settings), pdf_variants=pdf_variants)
