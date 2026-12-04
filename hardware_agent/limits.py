"""Спільний облік кроків, часу, повторів і резервів модельного запиту."""

import asyncio
from dataclasses import dataclass
from time import monotonic


@dataclass(frozen=True)
class Limits:
    """Параметри одного запиту, незалежні від клієнтів моделі та інструментів."""

    steps: int = 10
    tokens: int = 64000
    output_tokens: int = 640
    context_tokens: int = 16000
    call_seconds: float = 55.0
    deadline_seconds: float = 120.0
    confirmation_seconds: float = 45.0
    retries: int = 1
    backoff_seconds: float = 0.15


class Stopped(Exception):
    """Робоча причина завершення запиту без нових викликів."""


class TemporaryFailure(Exception):
    """Безпечний опис повторюваного таймауту або відповіді 429/503."""


class ContractFailure(Exception):
    """Імена безпечних помилок валідації, без вихідних даних."""


class Meter:
    """Спільний монотонний лічильник одного запиту."""

    def __init__(self, limits: Limits):
        """Фіксує початкові бюджети і незмінний дедлайн."""
        self.limits = limits
        self.deadline = monotonic() + limits.deadline_seconds
        self.steps = 0
        self.used_tokens = 0
        self.reported_tokens = 0
        self.model_attempts = 0
        self.usage_unknown = 0

    def remaining(self) -> float:
        """Повертає решту дедлайну або зупиняє роботу."""
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise Stopped("deadline")
        return remaining

    def step(self) -> float:
        """Списує одну спробу й обмежує її таймаут рештою дедлайну."""
        left = self.remaining()
        if self.steps >= self.limits.steps:
            raise Stopped("step_limit")
        self.steps += 1
        return min(left, self.limits.call_seconds)

    def reserve(self, input_upper_bound: int) -> int:
        """Відкладає оцінку входу плюс максимум виходу до мережевої спроби."""
        amount = input_upper_bound + self.limits.output_tokens
        if amount > self.limits.context_tokens:
            raise Stopped("context_limit")
        if self.used_tokens + amount > self.limits.tokens:
            raise Stopped("token_limit")
        self.used_tokens += amount
        self.model_attempts += 1
        return amount

    def settle(self, reserved: int, actual: int | None) -> None:
        """Замінює резерв фактичним usage, якщо провайдер його підтвердив."""
        if actual is None:
            self.usage_unknown += 1
            return
        self.reported_tokens += actual
        self.used_tokens += actual - reserved

    async def pause(self, retry: int) -> None:
        """Чекає backoff, лише якщо після нього ще можливий крок."""
        delay = self.limits.backoff_seconds * 2 ** retry
        if self.steps >= self.limits.steps:
            raise Stopped("step_limit")
        if self.remaining() <= delay:
            raise Stopped("deadline")
        await asyncio.sleep(delay)
