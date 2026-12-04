"""Відтворювані збої інструментів тільки для контрольного harness."""

from collections import deque

from hardware_agent.limits import TemporaryFailure


class ToolFaults:
    """Відтворює сценарну послідовність перед валідацією результату."""

    def __init__(self, plan: dict[str, list[str]] | None = None):
        """Копіює план, щоб повторні прогони не ділили лічильники."""
        self.plan = {name: deque(items) for name, items in (plan or {}).items()}

    async def apply(self, name: str, operation):
        """Виконує операцію або підставляє заданий результат чи виняток."""
        pending = self.plan.get(name)
        fault = pending.popleft() if pending else None
        if fault in {"timeout", "429", "503"}:
            raise TemporaryFailure(fault)
        if fault == "exception":
            raise RuntimeError("Контрольний виняток інструмента")
        if fault == "changed_schema":
            return {"new_shape": "synthetic"}
        if fault == "empty":
            return {"hits": []}
        return await operation()
