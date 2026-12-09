"""Життєвий цикл локальної браузерної сесії у Redis."""

import asyncio
import json
import re
from dataclasses import asdict, dataclass
from hashlib import sha256
from hmac import compare_digest
from secrets import token_urlsafe

from redis.exceptions import RedisError

from .admission import state_unavailable
from .config import Settings
from .contracts import ApiFailure
from .passwords import verify_password


COOKIE_NAME = "hw4_session"
SESSION_TTL = 8 * 60 * 60
LOGIN_WINDOW = 60
LOGIN_LIMIT = 5
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")


@dataclass(frozen=True)
class WebSession:
    """Обліковий запис, версія входу і токен CSRF однієї сесії."""

    owner: str
    version: str
    csrf_token: str


def fingerprint(value: str) -> str:
    """Повертає непрозорий SHA-256 для пошуку у Redis."""
    return sha256(value.encode()).hexdigest()


def login_required() -> ApiFailure:
    """Створює спільну відповідь для відсутньої або простроченої сесії."""
    return ApiFailure(401, "login_required", "Увійдіть, щоб продовжити.")


class WebSessions:
    """Перевіряє пароль, строк дії сесії та доступ до браузерних дій."""

    def __init__(self, settings: Settings, redis):
        """Прив’язує налаштований обліковий запис до власника і версії пароля."""
        self.redis = redis
        self.origin = settings.web_origin
        self.prefix = f"{settings.namespace}:web"
        self.username = settings.web_username
        self.stored_hash = settings.web_password_hash.get_secret_value()
        self.owner = "web-" + fingerprint(self.username)
        self.version = fingerprint(self.stored_hash)
        self.password_slot = asyncio.Semaphore(1)

    def check_origin(self, origin: str | None) -> None:
        """Дозволяє браузерну зміну стану лише з налаштованого origin."""
        if origin != self.origin:
            raise ApiFailure(403, "invalid_origin", "Запит із цієї адреси заборонено.")

    async def login(self, username: str, password: str) -> tuple[str, WebSession]:
        """Обмежує спроби, перевіряє пароль і створює сесію з абсолютним TTL."""
        await self._admit_login()
        async with self.password_slot:
            valid_password = await asyncio.to_thread(verify_password, password, self.stored_hash)
        if not compare_digest(username.encode(errors="surrogatepass"), self.username.encode()) or not valid_password:
            raise ApiFailure(401, "invalid_credentials", "Неправильний логін або пароль.")
        token = token_urlsafe(32)
        session = WebSession(self.owner, self.version, token_urlsafe(32))
        try:
            await self.redis.set(self._key(token), json.dumps(asdict(session)), ex=SESSION_TTL)
        except RedisError:
            raise state_unavailable() from None
        return token, session

    async def _admit_login(self) -> None:
        """Атомарно обмежує спроби для єдиного облікового запису."""
        key = f"{self.prefix}:login:{self.owner}"
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                count, _, ttl = await pipe.incr(key).expire(key, LOGIN_WINDOW, nx=True).ttl(key).execute()
        except RedisError:
            raise state_unavailable() from None
        if count > LOGIN_LIMIT:
            raise ApiFailure(429, "login_rate_limit", "Забагато спроб входу.", retry_after=max(ttl, 1))

    async def read(self, token: str | None) -> WebSession:
        """Повертає чинну сесію поточної версії пароля."""
        if token is None or not TOKEN_PATTERN.fullmatch(token):
            raise login_required()
        try:
            raw = await self.redis.get(self._key(token))
        except RedisError:
            raise state_unavailable() from None
        try:
            session = WebSession(**json.loads(raw)) if raw else None
        except (ValueError, TypeError):
            session = None
        if (session is None or session.owner != self.owner or session.version != self.version
                or not isinstance(session.csrf_token, str) or not TOKEN_PATTERN.fullmatch(session.csrf_token)):
            raise login_required()
        return session

    async def authorize(self, token: str | None, origin: str | None, csrf: str | None) -> WebSession:
        """Перевіряє сесію та обидва підтвердження походження браузерного запиту."""
        session = await self.read(token)
        self.check_origin(origin)
        if csrf is None or not compare_digest(csrf.encode(), session.csrf_token.encode()):
            raise ApiFailure(403, "invalid_csrf", "Оновіть сторінку і повторіть дію.")
        return session

    async def logout(self, token: str) -> None:
        """Відкликає браузерну сесію на сервері."""
        try:
            await self.redis.delete(self._key(token))
        except RedisError:
            raise state_unavailable() from None

    def _key(self, token: str) -> str:
        """Будує ключ Redis без відкритого сесійного токена."""
        return f"{self.prefix}:session:{fingerprint(token)}"
