"""Події запиту для перевірок без текстів сесій і сирих аргументів."""

from time import monotonic
from uuid import uuid4


class Trace:
    """Тримає лише контрольовані службові поля подій одного запиту."""

    def __init__(self, versions: dict):
        """Створює ID запиту, початок вимірювання і версії конфігурації."""
        self.run_id = uuid4().hex
        self.started = monotonic()
        self.versions = versions
        self.events = []

    def emit(self, event: str, **fields) -> None:
        """Додає подію з дозволеними кодами, числами та ID доказів."""
        self.events.append({"event": event, "ms": round((monotonic() - self.started) * 1000, 3), **fields})

    def record(self) -> dict:
        """Повертає серіалізований запис без історії діалогу."""
        return {"run_id": self.run_id, "versions": self.versions, "events": self.events}
