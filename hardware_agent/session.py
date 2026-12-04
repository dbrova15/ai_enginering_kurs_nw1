"""Обмежений контекст лише активної розмови."""

from collections import deque
from dataclasses import dataclass
from uuid import uuid4


@dataclass(frozen=True)
class Exchange:
    """Повна пара реплік з ID, на який користувач може дати відгук."""

    reply_id: str
    user: str
    assistant: str

    @property
    def token_bound(self) -> int:
        """Оцінює верхню межу пам'яті за байтами й службовою обгорткою."""
        return len(self.user.encode("utf-8")) + len(self.assistant.encode("utf-8")) + 128


class Session:
    """Зберігає останні повні пари, очищає їх по FIFO та ізолює сесії."""

    def __init__(self, token_bound: int = 2400, exchange_limit: int = 6):
        """Створює новий незалежний ID і фіксує дві межі пам'яті."""
        self.id = uuid4().hex
        self.token_bound, self.exchange_limit = token_bound, exchange_limit
        self.exchanges = deque()

    def contains(self, reply_id: str) -> bool:
        """Перевіряє, чи відповідь ще є в контексті поточної сесії."""
        return any(exchange.reply_id == reply_id for exchange in self.exchanges)

    def remember(self, exchange: Exchange) -> None:
        """Додає пару і видаляє старі пари до виконання обох лімітів."""
        self.exchanges.append(exchange)
        while (len(self.exchanges) > self.exchange_limit
               or sum(item.token_bound for item in self.exchanges) > self.token_bound):
            self.exchanges.popleft()

    def context(self) -> list[dict]:
        """Серіалізує повні пари разом із доступними ідентифікаторами."""
        return [{"reply_id": item.reply_id, "user": item.user, "assistant": item.assistant}
                for item in self.exchanges]
