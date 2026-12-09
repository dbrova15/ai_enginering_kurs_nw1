"""HTTP-маршрути входу, відновлення та завершення браузерної сесії."""

from fastapi import APIRouter, Request, Response
from pydantic import Field, SecretStr

from .auth import COOKIE_NAME, SESSION_TTL, WebSession, WebSessions
from .contracts import ApiFailure, Record


router = APIRouter(prefix="/auth")


class LoginBody(Record):
    """Передає тільки обмежені за довжиною облікові дані."""

    username: str = Field(min_length=1, max_length=80)
    password: SecretStr = Field(min_length=1, max_length=256)


def get_sessions(request: Request) -> WebSessions:
    """Повертає налаштований сервіс або контрольовану помилку налаштування."""
    sessions = request.app.state.web_sessions
    if sessions is None:
        raise ApiFailure(503, "web_login_unconfigured", "Налаштуйте локальний логін і хеш пароля у .env.")
    return sessions


async def authorize_browser(request: Request) -> WebSession:
    """Перевіряє браузерну сесію та CSRF для зміни стану."""
    return await get_sessions(request).authorize(
        request.cookies.get(COOKIE_NAME), request.headers.get("Origin"), request.headers.get("X-CSRF-Token"),
    )


def session_payload(request: Request, session: WebSession) -> dict:
    """Видає браузеру CSRF і перелік провайдерів без їхніх облікових даних."""
    return {"csrf_token": session.csrf_token, "providers": list(request.app.state.runtime.models)}


@router.post("/login")
async def login(body: LoginBody, request: Request, response: Response) -> dict:
    """Створює cookie і повертає браузеру дані нової сесії."""
    sessions = get_sessions(request)
    sessions.check_origin(request.headers.get("Origin"))
    token, session = await sessions.login(body.username, body.password.get_secret_value())
    response.set_cookie(COOKIE_NAME, token, max_age=SESSION_TTL, httponly=True, samesite="strict",
                        secure=sessions.origin.startswith("https://"))
    return session_payload(request, session)


@router.get("/session")
async def session(request: Request) -> dict:
    """Відновлює дані чинної сесії після перезавантаження сторінки."""
    current = await get_sessions(request).read(request.cookies.get(COOKIE_NAME))
    return session_payload(request, current)


@router.post("/logout", status_code=204)
async def logout(request: Request) -> Response:
    """Відкликає сесію і прибирає cookie з браузера."""
    await authorize_browser(request)
    sessions = get_sessions(request)
    await sessions.logout(request.cookies[COOKIE_NAME])
    response = Response(status_code=204)
    response.delete_cookie(COOKIE_NAME, httponly=True, samesite="strict", secure=sessions.origin.startswith("https://"))
    return response
