"""Спільні статуси Redis для задач, які виконують окремі процеси FastAPI."""

import asyncio
from contextlib import suppress
from time import monotonic
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import RedisError

from .admission import state_unavailable
from .config import Settings
from .contracts import ApiFailure, JobStatus
from .guardrails import mask_payload


JOB_LEASE_SECONDS = 30
JOB_LEASE_RENEW_SECONDS = 10

POLL = """
local raw = redis.call('GET', KEYS[1])
if not raw then return false end
local job = cjson.decode(raw)
if job.owner ~= ARGV[1] then return false end
if (job.status == 'queued' or job.status == 'running') and redis.call('GET', KEYS[2]) ~= job.generation then
    job.status = 'interrupted'
    raw = cjson.encode(job)
    redis.call('SET', KEYS[1], raw, 'XX', 'KEEPTTL')
end
return raw
"""

TRANSITION = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local job = cjson.decode(raw)
if job.generation ~= ARGV[1] or job.status ~= ARGV[2] then return 0 end
if redis.call('GET', KEYS[2]) ~= job.generation then return 0 end
if ARGV[3] == 'running' then redis.call('EXPIRE', KEYS[2], ARGV[4]) end
redis.call('SET', KEYS[1], ARGV[5], 'XX', 'KEEPTTL')
return 1
"""

RENEW = """
local raw = redis.call('GET', KEYS[1])
if not raw or redis.call('GET', KEYS[2]) ~= ARGV[1] then return 0 end
local job = cjson.decode(raw)
if job.status == 'running' then return redis.call('EXPIRE', KEYS[2], ARGV[2]) end
if job.status == 'queued' then return 1 end
return 0
"""


class StoredJob(JobStatus):
    """Закриті метадані задачі з власником і поколінням процесу."""

    owner: str
    generation: str


class Jobs:
    """Тримає локальний ліміт виконань і спільні статуси з мітками виконавців."""

    def __init__(self, redis: Redis, settings: Settings):
        """Виділяє окреме покоління й облік поновлень для цього процесу."""
        self.redis = redis
        self.settings = settings
        self.generation = uuid4().hex
        self.pending: dict[str, asyncio.Task[None] | None] = {}

    def _key(self, job_id: str) -> str:
        """Визначає Redis-ключ без збереження запиту користувача."""
        return f"{self.settings.namespace}:job:{job_id}"

    def _lease_key(self, job_id: str) -> str:
        """Визначає ключ тимчасової мітки активного виконавця."""
        return f"{self._key(job_id)}:lease"

    async def create(self, owner: str) -> StoredJob:
        """Резервує місце й атомарно записує статус та мітку до надсилання 202."""
        if len(self.pending) >= self.settings.max_jobs:
            raise ApiFailure(503, "job_capacity", "Фонові задачі зайняті. Спробуйте пізніше.", retry_after=5)
        job = StoredJob(job_id=uuid4().hex, owner=owner, generation=self.generation, status="queued")
        ttl = self.settings.job_ttl_seconds
        self.pending[job.job_id] = None
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.set(self._key(job.job_id), job.model_dump_json(), ex=ttl)
                pipe.set(self._lease_key(job.job_id), self.generation, ex=JOB_LEASE_SECONDS)
                await pipe.execute()
        except BaseException as error:
            self.pending.pop(job.job_id, None)
            if isinstance(error, RedisError):
                raise state_unavailable() from None
            raise
        self.pending[job.job_id] = asyncio.create_task(self._renew_lease(job.job_id, monotonic() + ttl))
        return job

    async def get(self, job_id: str, owner: str) -> JobStatus:
        """Атомарно читає статус власника й позначає задачу без виконавця перерваною."""
        try:
            raw = await self.redis.eval(POLL, 2, self._key(job_id), self._lease_key(job_id), owner)
        except RedisError:
            raise state_unavailable() from None
        if raw is None:
            raise ApiFailure(404, "job_not_found", "Фонову задачу не знайдено.")
        job = StoredJob.model_validate_json(raw)
        public = job.model_dump(exclude={"owner", "generation"})
        public["result"] = mask_payload(public["result"])
        return JobStatus.model_validate(public)

    async def transition(self, job: StoredJob, status: str, **fields) -> StoredJob | None:
        """Змінює стан за збігу покоління, статусу й чинної мітки виконавця."""
        updated = StoredJob.model_validate({**job.model_dump(), **fields, "status": status})
        try:
            changed = await self.redis.eval(TRANSITION, 2, self._key(job.job_id), self._lease_key(job.job_id),
                                            job.generation, job.status, status, JOB_LEASE_SECONDS, updated.model_dump_json())
        except RedisError:
            raise state_unavailable() from None
        return updated if changed else None

    async def _renew_lease(self, job_id: str, until: float) -> None:
        """Подовжує мітку виконання, а початковій мітці queued дає спливти."""
        key, lease_key = self._key(job_id), self._lease_key(job_id)
        while (remaining := until - monotonic()) > 0:
            await asyncio.sleep(min(JOB_LEASE_RENEW_SECONDS, remaining))
            if monotonic() >= until:
                break
            try:
                if not await self.redis.eval(RENEW, 2, key, lease_key, self.generation, JOB_LEASE_SECONDS):
                    break
            except RedisError:
                # Після короткого збою наступне поновлення ще може встигнути до спливу мітки.
                continue
        self.pending.pop(job_id, None)

    async def release(self, job: StoredJob) -> None:
        """Звільняє місце після завершення або скасування фонового виконання."""
        await self._release((job.job_id,))

    async def close(self) -> None:
        """Припиняє поновлення міток цього процесу до закриття Redis."""
        await self._release(tuple(self.pending))

    async def _release(self, job_ids: tuple[str, ...]) -> None:
        """Спершу зупиняє поновлення, потім прибирає мітки або лишає їх до спливу."""
        tasks = [task for job_id in job_ids if (task := self.pending.pop(job_id, None)) is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if job_ids:
            with suppress(RedisError):
                await self.redis.delete(*(self._lease_key(job_id) for job_id in job_ids))
