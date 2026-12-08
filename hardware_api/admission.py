"""Ліміти клієнта, Redis-резерв токенів і перевірка ключа."""

from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
from time import time

from redis.asyncio import Redis
from redis.exceptions import RedisError

from .config import Settings
from .contracts import ApiFailure


# Добовий бюджет UTC. Запис живе ще одну добу для пізнього уточнення.
DAY = 86_400

RESERVE = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local amount = tonumber(ARGV[1])
if redis.call('EXISTS', KEYS[2]) == 1 then return 1 end
if current + amount > tonumber(ARGV[2]) then return 0 end
redis.call('INCRBY', KEYS[1], amount)
redis.call('EXPIRE', KEYS[1], ARGV[3], 'NX')
redis.call('SET', KEYS[2], amount, 'EX', ARGV[3])
return 1
"""

SETTLE = """
local reserved = redis.call('GET', KEYS[2])
if not reserved or reserved == 'settled' then return 0 end
if redis.call('EXISTS', KEYS[1]) == 1 then
    redis.call('INCRBY', KEYS[1], tonumber(ARGV[1]) - tonumber(reserved))
end
redis.call('SET', KEYS[2], 'settled', 'KEEPTTL')
return 1
"""


@dataclass(frozen=True)
class Reservation:
    """Прив’язка резерву до клієнта, добового вікна і виконання."""

    counter_key: str
    lease_key: str
    ceiling: int


class Admission:
    """Керує атомарним обліком у Redis для всіх точок входу API."""

    def __init__(self, redis: Redis, settings: Settings, *, clock=time):
        """Приймає налаштування й годинник, який можна контролювати в тесті."""
        self.redis = redis
        self.settings = settings
        self.clock = clock

    def identify(self, api_key: str | None) -> str:
        """Перевіряє ключ і повертає його непрозорий ID для записів Redis."""
        if api_key is not None and any(compare_digest(api_key.encode(), key.get_secret_value().encode())
                                       for key in self.settings.api_keys):
            return sha256(api_key.encode()).hexdigest()
        raise ApiFailure(401, "invalid_api_key", "Потрібен чинний API-ключ.")

    async def rate(self, client: str) -> int:
        """Збільшує лічильник і термін дії за одну транзакцію, повертає заповненість."""
        window = self.settings.rate_window_seconds
        now = int(self.clock())
        bucket, elapsed = divmod(now, window)
        remaining = window - elapsed
        key = f"{self.settings.namespace}:rate:{client}:{bucket}"
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                pipe.expire(key, remaining, nx=True)
                used, _ = await pipe.execute()
        except RedisError:
            raise state_unavailable() from None
        if used > self.settings.requests_per_window:
            raise ApiFailure(429, "rate_limit", "Вичерпано ліміт запитів.", retry_after=remaining)
        return used

    async def reserve(self, client: str, run_id: str, maximum: int) -> Reservation:
        """Атомарно резервує доступні добові токени до першого виклику моделі."""
        day, elapsed = divmod(int(self.clock()), DAY)
        remaining = DAY - elapsed
        key = f"{self.settings.namespace}:budget:{client}:{day}"
        lease = Reservation(key, f"{key}:{run_id}", maximum)
        try:
            granted = await self.redis.eval(RESERVE, 2, lease.counter_key, lease.lease_key, maximum,
                                            self.settings.daily_tokens, remaining + DAY)
        except RedisError:
            raise state_unavailable() from None
        if not granted:
            raise ApiFailure(429, "daily_budget", "Вичерпано добовий бюджет токенів.", retry_after=remaining)
        return lease

    async def settle(self, lease: Reservation, used: int) -> None:
        """Один раз замінює резерв списаними токенами в початковому добовому вікні."""
        await self.redis.eval(SETTLE, 2, lease.counter_key, lease.lease_key, max(0, used))


def state_unavailable() -> ApiFailure:
    """Повертає контрольовану відмову, коли Redis не підтвердив стан."""
    return ApiFailure(503, "state_unavailable", "Тимчасово недоступні ліміти або стан задач. Спробуйте пізніше.")
