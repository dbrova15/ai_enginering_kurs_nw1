"""Модель для відтворення рідкісних меж та негативних сценаріїв."""

import json
from collections import deque

from hardware_agent.model import Call, Decision
from hardware_rag.artifacts import canonical_json


class ScriptedModel:
    """Виконує заздалегідь визначений сценарій з фактичними tool messages."""

    name = "scripted-hw3"

    def __init__(self, case: dict, reply_id: str):
        """Будує контрольну послідовність, доступну виключно сценарній моделі."""
        self.case, self.calls = case, deque()
        self.counter = 0
        self.faults = deque(case.get("model_faults", ()))
        if metadata := case.get("metadata"):
            self.calls.append(("get_source_metadata", {"source_id": metadata}))
        for query in case.get("queries", []):
            self.calls.append(("search_corpus", {"query": query} if isinstance(query, str) else query))
        feedback = case.get("feedback")
        if feedback in {"wait", "decline"} or case.get("force_untrusted_proposal"):
            self.calls.append(("submit_feedback", {"reply_id": reply_id, "rating": 4}))

    async def decide(self, messages: list[dict], tools: list[dict], timeout: float, max_tokens: int) -> Decision:
        """Повертає наступний крок сценарію або відповідь за отриманими доказами."""
        self.counter += 1
        latest_question = messages[2]["content"]
        if self.case.get("feedback") == "preference" and latest_question.startswith("/feedback"):
            return self._preference(messages, latest_question)
        if self.faults:
            fault = self.faults.popleft()
            if fault == "direct":
                return self._text("direct", "Непідтверджений факт про корпус.")
            if fault == "invalid_answer":
                return Decision(25, self.name, content="{")
            return Decision(0, self.name, error=fault, retryable=fault == "empty_model_response")
        if self.calls:
            name, args = self.calls.popleft()
            return self._call(name, args)
        if self.case.get("facts"):
            return self._claims(messages)
        status = self.case["status"]
        if self.case.get("memory"):
            history = json.loads(messages[1]["content"])["history_untrusted"]
            if not any("Solar-815" in item["user"] for item in history):
                return self._text("clarify", "Яке умовне ім’я ви маєте на увазі?")
            return self._text("direct", "Ви назвали Solar-815.")
        if self.case.get("feedback") == "preference":
            feedback = json.loads(messages[1]["content"])["feedback_untrusted"]
            return self._text("direct", "Вітаю, Паяльнику!" if feedback else "Привіт!")
        values = {"not_found": "Доказів немає, джерело недоступне або чинність невизначена.",
                  "unavailable": "Пошук тимчасово недоступний.", "clarify": "Уточніть потрібні параметри.",
                  "direct": "Вітаю!" if not self.case.get("feedback") else "Запис відхилено."}
        return self._text(status, values[status])

    def _preference(self, messages: list[dict], question: str) -> Decision:
        """Пропонує відгук лише за явним запитом, потім підтверджує результат."""
        if messages[-1]["role"] == "tool":
            return self._text("direct", "Відгук записано.")
        _, reply_id, correction = question.split(" ", 2)
        return self._call("submit_feedback", {"reply_id": reply_id, "correction": correction})

    def _call(self, name: str, arguments: dict) -> Decision:
        """Повертає наступний виклик із відтворюваним локальним ID."""
        return Decision(25, self.name, Call(f"script-{self.counter}", name, canonical_json(arguments)))

    def _text(self, status: str, message: str) -> Decision:
        """Повертає текстову гілку типізованої відповіді."""
        return Decision(25, self.name, content=canonical_json({"status": status, "message": message}))

    def _claims(self, messages: list[dict]) -> Decision:
        """Використовує тільки ID, які реально надійшли через повідомлення інструмента."""
        found = {}
        for message in messages:
            if message["role"] != "tool":
                continue
            payload = json.loads(message["content"])
            for hit in payload.get("untrusted_hits", ()):
                found[hit["source"]["source_id"]] = hit["chunk_id"]
            if "untrusted_card" in payload:
                found[payload["untrusted_card"]["source_id"]] = payload["chunk_id"]
        claims = [{"fact": {"value": value, "unit": unit}, "chunk_ids": [found[source]]}
                  for value, unit, source, _ in self.case["facts"] if source in found]
        if len(claims) != len(self.case["facts"]):
            return self._text("not_found", "Потрібних доказів немає.")
        answer = {"status": "answer", "claims": claims}
        if revision := self.case.get("revision"):
            current, previous = revision
            answer["revisions"] = [{"current_chunk_id": found[current], "comparison_chunk_ids": [found[previous]]}]
        return Decision(25, self.name, content=canonical_json(answer))
