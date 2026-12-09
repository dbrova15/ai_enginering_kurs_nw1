"""Створення FastAPI та керування життєвим циклом спільних ресурсів."""

from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.requests import ClientDisconnect

from hardware_rag.config import ROOT

from .auth import WebSessions
from .auth_routes import router as auth_router
from .config import Settings
from .contracts import ApiFailure, ErrorResponse
from .routes import router
from .runtime import build_runtime


WEB_ROOT = Path(__file__).resolve().with_name("web")


class RequestTrace:
    """Веде одне gateway-трасування від вхідного запиту до закриття тіла."""

    def __init__(self, app):
        """Зберігає ASGI-застосунок без створення ресурсів на імпорті."""
        self.app = app

    async def __call__(self, scope, receive, send):
        """Додає trace_id до заголовків і записує безпечний результат обробки."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        runtime = scope["app"].state.runtime
        state = scope.setdefault("state", {})
        trace = state["trace"] = runtime.obs.trace()
        started = False

        async def traced_send(message) -> None:
            """Позначає відкриття відповіді та додає ID для кореляції."""
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                state.setdefault("outcome", f"http_{message['status']}")
                headers = [*message.get("headers", []), (b"x-trace-id", trace.run_id.encode("ascii"))]
                if scope["path"].startswith("/auth/"):
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, traced_send)
        except ClientDisconnect:
            state["outcome"] = "cancelled"
        except Exception:
            state["outcome"] = "internal_error"
            if not started:
                error = ErrorResponse(trace_id=trace.run_id, code="internal_error", message="Не вдалося завершити запит.")
                await JSONResponse(error.model_dump(), status_code=500)(scope, receive, traced_send)
        finally:
            is_query = scope["method"] == "POST" and scope["path"] in {"/ask", "/ask/stream"}
            runtime.obs.finish(trace, state.get("outcome", "cancelled"), source="query" if is_query else "service")


def create_app(settings: Settings | None = None, *, builder=build_runtime) -> FastAPI:
    """Створює API з можливістю підміни runtime в локальних тестах."""
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Відкриває один runtime після запуску та закриває після drain."""
        if settings is None:
            load_dotenv(ROOT / ".env")
        config = settings if settings is not None else Settings.from_environment()
        app.state.runtime = await builder(config)
        app.state.web_sessions = WebSessions(config, app.state.runtime.redis) if config.web_username else None
        try:
            yield
        finally:
            await app.state.runtime.close()

    app = FastAPI(title="HardwareResearch AI · ДЗ4", lifespan=lifespan)
    app.add_middleware(RequestTrace)
    app.include_router(router)
    app.include_router(auth_router)
    app.mount("/web", StaticFiles(directory=WEB_ROOT / "assets"), name="web")

    @app.get("/", include_in_schema=False)
    async def browser_ui() -> FileResponse:
        """Віддає сторінку агента з політикою доступу лише до локального API."""
        return FileResponse(
            WEB_ROOT / "index.html",
            headers={"Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
                     "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"},
        )

    @app.exception_handler(ApiFailure)
    async def api_error(request: Request, error: ApiFailure) -> JSONResponse:
        """Повертає типізовану помилку з Retry-After для квот і насичення."""
        request.state.outcome = error.code
        headers = {"Retry-After": str(error.retry_after)} if error.retry_after is not None else None
        return JSONResponse(error.response(request.state.trace.run_id).model_dump(), error.status, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, _error: RequestValidationError) -> JSONResponse:
        """Повертає 422 без значень полів і сирого опису помилки валідації."""
        request.state.outcome = "invalid_request"
        error = ErrorResponse(trace_id=request.state.trace.run_id, code="invalid_request",
                              message="Запит не відповідає схемі API.")
        return JSONResponse(error.model_dump(), 422)

    return app


app = create_app()
