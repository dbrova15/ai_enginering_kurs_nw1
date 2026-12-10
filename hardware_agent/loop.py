"""Обмежений цикл від поточної репліки до перевіреної відповіді."""

import re
from dataclasses import asdict, dataclass, field
from datetime import date
from uuid import uuid4

from hardware_agent.answer_repair import AnswerRepair
from hardware_agent.answers import Answer, QueryMode, check_outcome, parse_answer
from hardware_agent.limits import ContractFailure, Limits, Meter, Stopped
from hardware_agent.model import call_model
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

    def __init__(self, model, toolbox: Toolbox, prompt: tuple, versions: dict, mask, *,
                 prepare_messages=None, repair: AnswerRepair | None = None):
        """Приймає адаптери, фільтр повідомлень і необов’язковий структурований повтор."""
        self.model, self.toolbox, self.mask = model, toolbox, mask
        self.prepare_messages = prepare_messages
        self.repair = repair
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
                answer = await self._run(question, messages, evidence, context, mode)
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

    async def _run(self, question: str, messages: list[dict], evidence: dict[str, Evidence], ctx: ToolContext,
                   mode: QueryMode) -> Answer:
        """Приймає одне рішення за крок і пов'язує tool message із його ID."""
        seen_calls = set()
        corrected = False
        structured_first_attempt = False
        while True:
            repair = self.repair if evidence and not corrected else None
            first_answer = repair is not None and repair.structure_first_answer and not structured_first_attempt
            if first_answer:
                structured_first_attempt = True
                ctx.trace.emit("answer_attempt", decision="structured_first")
                decision = await self._call_model(repair.messages(question, messages, evidence, ctx.as_of), ctx,
                                                  response_schema=repair.response_format)
            else:
                decision = await self._call_model(messages, ctx)
            truncated = decision.error == "truncated_model_response"
            if decision.error and not (truncated and repair is not None):
                raise ContractFailure(decision.error)
            if decision.call:
                if first_answer:
                    raise ContractFailure("invalid_model_decision")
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
                if truncated:
                    raise ContractFailure(decision.error)
                answer = self._validate_answer(decision.content, messages, evidence, ctx, mode)
                if first_answer and answer.status == "not_found":
                    ctx.trace.emit("answer_attempt", decision="search_fallback")
                    messages.append({"role": "user", "content":
                                     "Звір, чи додатковий пошук дасть потрібні докази. "
                                     "Якщо уточнити результат неможливо, поверни фінальну відповідь."})
                    continue
                return answer
            except ContractFailure as error:
                code = str(error)
                ctx.trace.emit("answer_error", code=code)
                if corrected:
                    raise
                if repair is not None and code in {"truncated_model_response", "invalid_answer"}:
                    return await self._repair_answer(repair, question, messages, evidence, ctx, mode)
                corrected = True
                messages.append({"role": "user", "content": _correction(code)})

    async def _repair_answer(self, repair: AnswerRepair, question: str, messages: list[dict],
                             evidence: dict[str, Evidence], ctx: ToolContext, mode: QueryMode) -> Answer:
        """Один раз генерує відповідь без інструментів і перевіряє вихідні докази."""
        outbound = repair.messages(question, messages, evidence, ctx.as_of)
        ctx.trace.emit("answer_attempt", decision="structured_repair")
        decision = await self._call_model(outbound, ctx, response_schema=repair.response_format,
                                          allow_transport_retry=repair.allow_transport_retry)
        if decision.error:
            raise ContractFailure(decision.error)
        try:
            if decision.call:
                raise ContractFailure("invalid_model_decision")
            return self._validate_answer(decision.content, messages, evidence, ctx, mode)
        except ContractFailure as error:
            ctx.trace.emit("answer_error", code=str(error))
            raise

    def _validate_answer(self, content: str | None, messages: list[dict], evidence: dict[str, Evidence],
                         ctx: ToolContext, mode: QueryMode) -> Answer:
        """Застосовує однакову валідацію схеми, цитат і статусу до обох спроб."""
        answer = parse_answer(content or "", evidence, self.mask)
        return check_outcome(answer, messages, evidence, ctx.as_of, ctx.feedback_intent, mode=mode)

    async def _call_model(self, messages: list[dict], ctx: ToolContext, *, response_schema: dict | None = None,
                          allow_transport_retry: bool = True):
        """Готує запит до моделі й вимикає інструменти під час генерації за схемою."""
        outbound = messages if self.prepare_messages is None else self.prepare_messages(messages, ctx.trace)
        tools = self.tools if response_schema is None else []
        return await call_model(self.model, outbound, tools, ctx.meter, ctx.trace, response_schema=response_schema,
                                allow_transport_retry=allow_transport_retry)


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
