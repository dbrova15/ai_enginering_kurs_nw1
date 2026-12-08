"""Кеш перевірених відповідей із прив'язкою до контексту виконання."""

from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from hardware_rag.artifacts import digest

from .config import Settings
from .contracts import AnswerBody


class AnswerCache:
    """Зберігає лише безпечний payload без ID запиту та термінальних помилок."""

    def __init__(self, redis: Redis, settings: Settings):
        """Приймає async Redis, TTL і перемикач експерименту."""
        self.redis = redis
        self.settings = settings

    def key(self, client: str, question: str, identity: dict) -> str:
        """Хешує нормалізоване питання разом із правами, версіями й конфігурацією."""
        signature = digest({"client": client, "question": question.strip(), "identity": identity})
        return f"{self.settings.namespace}:answer:{signature}"

    async def get(self, key: str) -> AnswerBody | None:
        """Валідує запис під час читання й обробляє пошкодження як промах кешу."""
        if not self.settings.cache_enabled:
            return None
        try:
            stored = await self.redis.get(key)
            return AnswerBody.model_validate_json(stored) if stored else None
        except (ValidationError, RedisError):
            return None

    async def put(self, key: str, answer: AnswerBody) -> None:
        """Зберігає повну відповідь із TTL або передає виклику помилку Redis."""
        if self.settings.cache_enabled and answer.answer.status == "answer" and not answer.partial:
            await self.redis.set(key, answer.model_dump_json(), ex=self.settings.cache_ttl_seconds)
