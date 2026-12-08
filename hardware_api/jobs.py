"""Redis-статус та життєвий цикл задач одного процесу FastAPI."""

from time import monotonic
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import RedisError

from .admission import state_unavailable
from .config import Settings
from .contracts import ApiFailure, JobStatus


TRANSITION = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local job = cjson.decode(raw)
if job.generation ~= ARGV[1] or job.status ~= ARGV[2] then return 0 end
redis.call('SET', KEYS[1], ARGV[3], 'XX', 'KEEPTTL')
return 1
"""


class StoredJob(JobStatus):
    """Закриті метадані задачі з власником і поколінням процесу."""

    owner: str
    generation: str


class Jobs:
    """Тримає обмежений перелік активних ID та безпечні статуси в Redis."""

    def __init__(self, redis: Redis, settings: Settings):
        """Створює покоління для виявлення задач, перерваних перезапуском API."""
        self.redis = redis
        self.settings = settings
        self.generation = uuid4().hex
        self.pending: dict[str, float] = {}

    def _key(self, job_id: str) -> str:
        """Визначає Redis-ключ без збереження запиту користувача."""
        return f"{self.settings.namespace}:job:{job_id}"

    async def create(self, owner: str) -> StoredJob:
        """Резервує місце та записує початковий стан до надсилання 202."""
        now = monotonic()
        self.pending = {key: expiry for key, expiry in self.pending.items() if expiry > now}
        if len(self.pending) >= self.settings.max_jobs:
            raise ApiFailure(503, "job_capacity", "Фонові задачі зайняті. Спробуйте пізніше.", retry_after=5)
        job = StoredJob(job_id=uuid4().hex, owner=owner, generation=self.generation, status="queued")
        self.pending[job.job_id] = now + self.settings.job_ttl_seconds
        try:
            await self.redis.set(self._key(job.job_id), job.model_dump_json(), ex=self.settings.job_ttl_seconds)
        except BaseException as error:
            self.release(job)
            if isinstance(error, RedisError):
                raise state_unavailable() from None
            raise
        return job

    async def get(self, job_id: str, owner: str) -> JobStatus:
        """Перевіряє власника й позначає interrupted, якщо виконавець відсутній."""
        job = await self._read(job_id, owner)
        active = job.generation == self.generation and job_id in self.pending
        if job.status in ("queued", "running") and not active:
            updated = await self.transition(job, "interrupted")
            job = updated if updated is not None else await self._read(job_id, owner)
        return JobStatus.model_validate(job.model_dump(exclude={"owner", "generation"}))

    async def _read(self, job_id: str, owner: str) -> StoredJob:
        """Читає задачу, повертаючи однакову 404 для чужого й невідомого ID."""
        try:
            raw = await self.redis.get(self._key(job_id))
        except RedisError:
            raise state_unavailable() from None
        if raw is not None:
            job = StoredJob.model_validate_json(raw)
            if job.owner == owner:
                return job
        raise ApiFailure(404, "job_not_found", "Фонову задачу не знайдено.")

    async def transition(self, job: StoredJob, status: str, **fields) -> StoredJob | None:
        """Змінює стан лише за збігу покоління та попереднього значення в Redis."""
        updated = StoredJob.model_validate({**job.model_dump(), **fields, "status": status})
        try:
            changed = await self.redis.eval(TRANSITION, 1, self._key(job.job_id), job.generation,
                                            job.status, updated.model_dump_json())
        except RedisError:
            raise state_unavailable() from None
        return updated if changed else None

    def release(self, job: StoredJob) -> None:
        """Звільняє місце після завершення або скасування фонового виконання."""
        self.pending.pop(job.job_id, None)
