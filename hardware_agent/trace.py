"""Події запиту для перевірок без текстів сесій і сирих аргументів."""

from time import monotonic
from uuid import uuid4


class Trace:
    """Тримає лише контрольовані службові поля подій одного запиту."""

    def __init__(self, versions: dict, *, run_id: str | None = None, observe=None):
        """Задає ID, службові версії та необов’язкового спостерігача подій."""
        self.run_id = run_id or uuid4().hex
        self.started = monotonic()
        self.versions = versions
        self.events = []
        self.observe = observe

    def emit(self, event: str, **fields) -> None:
        """Додає подію з дозволеними кодами, числами та ID доказів."""
        record = {"event": event, "ms": round((monotonic() - self.started) * 1000, 3), **fields}
        self.events.append(record)
        if self.observe is not None:
            self.observe(record)

    def record(self) -> dict:
        """Повертає серіалізований запис без історії діалогу."""
        return {"run_id": self.run_id, "versions": self.versions, "events": self.events}
