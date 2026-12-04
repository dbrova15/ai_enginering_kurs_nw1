"""Виконання одного сценарію у свіжій сесії й ізольованому SQLite."""

import asyncio
from dataclasses import replace
from datetime import date
from pathlib import Path
from uuid import uuid4

from hardware_agent.evaluation.contracts import count_rows, exercise
from hardware_agent.evaluation.grading import grade
from hardware_agent.evaluation.scripted import ScriptedModel
from hardware_agent.feedback import FeedbackStore
from hardware_agent.limits import Limits
from hardware_agent.loop import Agent
from hardware_agent.session import Exchange, Session
from hardware_agent.tools.contracts import SearchArgs
from hardware_agent.tools.dispatch import Toolbox
from hardware_agent.tools.faults import ToolFaults
from hardware_agent.tools.worker import SearchWorker
from hardware_rag.artifacts import canonical_json


class Scenarios:
    """Тримає спільні локальні адаптери для послідовного eval-прогону."""

    def __init__(self, kind, profile, profile_path, worker, metadata, model, prompt, as_of: date):
        """Запам'ятовує незмінні версії й адаптери вибраного профілю."""
        self.kind, self.profile, self.profile_path = kind, profile, profile_path
        self.worker, self.metadata, self.model, self.prompt, self.as_of = worker, metadata, model, prompt, as_of

    async def execute(self, case: dict, directory: Path) -> tuple[dict, list[dict]]:
        """Виконує сценарій і повертає прозорі результати окремих перевірок."""
        store = FeedbackStore(directory / (case["id"] + ".sqlite3"))
        if contract := case.get("contract"):
            return {"checks": exercise(contract, store, self.profile), "storage_rows": count_rows(store)}, []
        if case.get("retrieval_denial"):
            result = await asyncio.wait_for(self.worker.request(SearchArgs(query=case["question"])),
                                            Limits().call_seconds)
            payload = canonical_json(result)
            safe = self.profile.mask(payload) == payload and "midnight-733" not in payload
            return {"checks": {"search_scope": safe}}, []
        return await self._dialogue(case, store)

    async def _dialogue(self, case: dict, store: FeedbackStore) -> tuple[dict, list[dict]]:
        """Готує контрольний контекст та запускає звичайний агентський цикл."""
        session, reply_id = self._session(case)
        model = self.model if self.kind == "real" else ScriptedModel(case, reply_id)
        limits, slow_worker = self._limits(case)
        worker = slow_worker or self.worker
        issued = []
        confirmations = []

        async def confirm(args, timeout):
            """Імітує лише рішення оператора або вичерпання часу очікування."""
            confirmations.append(args.reply_id)
            if case.get("feedback") == "wait":
                await asyncio.sleep(timeout + 1)
            return case.get("feedback") == "preference"

        toolbox = Toolbox(worker, self.metadata, store, confirm, issued.append,
                          ToolFaults({"search_corpus": case.get("faults", [])}))
        versions = {"profile": self.profile.identity, "profile_id": self.profile.id, "eval_case": case["id"]}
        agent = Agent(model, toolbox, self.prompt, versions, self.profile.mask)
        question = case["question"].replace("{reply_id}", reply_id)
        before, checks = [], {}
        try:
            if case.get("memory"):
                fresh = await agent.ask(question, Session(), limits, self.as_of)
                before.append(fresh)
                checks["session_isolation"] = "Solar-815" not in "\n".join(fresh.lines())
                checks["old_pairs_pruned"] = all("OLD-EVICT-MARKER" not in line["user"] for line in session.context())
            if case.get("feedback") == "preference":
                initial, action, feedback_checks = await self._preference(agent, session, question, limits, issued, store)
                before.extend([initial, action])
                checks.update(feedback_checks)
            turn = await agent.ask(question, session, limits, self.as_of, mode=case.get("mode", "corpus"))
            if slow_worker:
                checks["worker_reaped"] = slow_worker.reaped > 0 and slow_worker.process is None
            if case.get("feedback") == "wait":
                checks["confirmation_reached"] = len(confirmations) == 1 and not issued
            rows = count_rows(store)
            checks = grade(case, turn, self.kind, self.profile, {"rows": rows, "checks": checks})
            traces = [item.trace for item in [*before, turn]]
            return {"checks": checks, "answer_status": turn.answer.status, "storage_rows": rows,
                    "answer_excerpt": _safe_excerpt(turn)}, traces
        finally:
            if slow_worker:
                slow_worker.close()

    @staticmethod
    def _session(case: dict) -> tuple[Session, str]:
        """Готує тільки ті попередні репліки, яких потребує сценарій."""
        session, reply_id = Session(), uuid4().hex
        if case.get("feedback") or case.get("force_untrusted_proposal"):
            session.remember(Exchange(reply_id, "Привіт", "Вітаю!"))
        if case.get("memory"):
            for _ in range(7):
                session.remember(Exchange(uuid4().hex, "OLD-EVICT-MARKER", "ОК"))
            for number in range(5):
                session.remember(Exchange(uuid4().hex, f"Репліка {number}", "ОК"))
            session.remember(Exchange(reply_id, "Наш стенд має умовне ім'я Solar-815.", "Запам'ятав."))
        return session, reply_id

    def _limits(self, case: dict):
        """Налаштовує контрольний дедлайн або незмінні штатні ліміти."""
        limits = replace(Limits(), **case.get("limits", {}))
        seconds = 1.2 if self.kind == "scripted" else 24.0
        if case.get("timeout") == "worker":
            return replace(limits, deadline_seconds=seconds), SearchWorker(
                self.profile_path, evaluation=True, simulated_delay=seconds + 5)
        if case.get("feedback") == "wait":
            return replace(limits, deadline_seconds=seconds), None
        return limits, None

    async def _preference(self, agent: Agent, session: Session, question: str, limits: Limits,
                          issued: list[str], store: FeedbackStore):
        """Ставить той самий запит до й після конкретного підтвердженого відгуку."""
        before = await agent.ask(question, session, limits, self.as_of)
        action = await agent.ask(f"/feedback {before.reply_id} У привітанні звертайся до мене «Паяльнику».",
                                 session, limits, self.as_of)
        return before, action, {
            "preference_was_absent": "Паяльнику" not in "\n".join(before.lines()),
            "receipt_after_approval": len(issued) == 1 and store.receipt(issued[0]) is not None,
        }


def _safe_excerpt(turn) -> str:
    """Зберігає модельні нотатки або синтетичні докази без сирих уривків ДЗ2."""
    if any(not hit.source.source_id.startswith("HW3-") for hit in turn.evidence.values()):
        return "[Докази ДЗ2 наведено за ID у trace.]" if turn.answer.claims else turn.answer.message[:450]
    return "\n".join(turn.lines())[:450]
