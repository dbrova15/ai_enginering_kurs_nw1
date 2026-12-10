"""Точки входу HTTP та SSE для агента й фонових задач."""

import asyncio
from contextlib import aclosing, suppress
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Path, Request, Response
from fastapi.responses import StreamingResponse
from redis.exceptions import RedisError

from hardware_agent.answer_repair import FULL_ANSWER_REPAIR

from .admission import state_unavailable
from .auth import COOKIE_NAME
from .auth_routes import authorize_browser
from .contracts import ApiFailure, AskRequest, AskResponse, ErrorResponse, JobAccepted, JobStatus, StreamAskRequest
from .jobs import StoredJob
from .runtime import Execution, Runtime


router = APIRouter()
PROGRESS = frozenset({"execution", "model_attempt", "tool_attempt", "retrieval"})


def get_runtime(request: Request) -> Runtime:
    """Повертає ресурси, створені під час lifespan."""
    return request.app.state.runtime


def get_model(request: Request):
    """Надає спільну модель і точку підміни для офлайн-тестів."""
    return get_runtime(request).model


async def authorize(request: Request, x_api_key: Annotated[str | None, Header()] = None) -> str:
    """Встановлює власника й застосовує ліміт до читання кешу або стану."""
    runtime = get_runtime(request)
    owner = runtime.admission.identify(x_api_key)
    await apply_rate(request, owner)
    return owner


async def apply_rate(request: Request, owner: str) -> None:
    """Застосовує ліміт за власником перед роботою з кешем або моделлю."""
    used = await get_runtime(request).admission.rate(owner)
    request.state.trace.emit("admission", rate_used=used)


async def stream_client(body: StreamAskRequest, request: Request, api_key: str | None, local_model):
    """Вибирає власника та модель, зберігаючи локальний контракт API-ключа."""
    runtime = get_runtime(request)
    if COOKIE_NAME not in request.cookies:
        owner = await authorize(request, api_key)
        if "history" in body.model_fields_set:
            raise ApiFailure(422, "history_requires_session", "Історія доступна у браузерній сесії.")
        if "provider" in body.model_fields_set:
            raise ApiFailure(422, "provider_requires_session", "Вибір провайдера доступний у браузерній сесії.")
        return owner, local_model
    if api_key is not None:
        raise ApiFailure(400, "ambiguous_credentials", "Передайте облікові дані одного типу.")
    session = await authorize_browser(request)
    if body.provider not in runtime.models:
        raise ApiFailure(422, "provider_unconfigured", "Оберіть налаштованого провайдера.")
    await apply_rate(request, session.owner)
    return session.owner, local_model if body.provider == "ollama" else runtime.models[body.provider]


@router.post("/ask", response_model=AskResponse)
async def ask(body: AskRequest, request: Request, owner: Annotated[str, Depends(authorize)],
              model=Depends(get_model)) -> AskResponse:
    """Повертає одну перевірену відповідь у JSON."""
    runtime, trace = get_runtime(request), request.state.trace
    prepared = await runtime.prepare(owner, runtime.check(body.question, trace), model, trace)
    response = await runtime.execute(prepared, model, trace)
    request.state.outcome = response.answer.status
    return response


@router.post("/ask/stream", response_class=StreamingResponse)
async def ask_stream(body: StreamAskRequest, request: Request, x_api_key: Annotated[str | None, Header()] = None,
                     model=Depends(get_model)) -> StreamingResponse:
    """Відкриває SSE після перевірок і вмикає структурований повтор для API-ключа."""
    runtime, trace = get_runtime(request), request.state.trace
    owner, model = await stream_client(body, request, x_api_key, model)
    checked = runtime.check(body.question, trace)
    browser = COOKIE_NAME in request.cookies
    prepared = await runtime.prepare(owner, checked, model, trace, history=body.history, browser=browser,
                                     repair=None if browser else FULL_ANSWER_REPAIR)
    return ReservedStream(request, runtime, prepared, model)


class ReservedStream(StreamingResponse):
    """Утримує резерв до завершення ASGI-відповіді, навіть без старту ітератора."""

    def __init__(self, request: Request, runtime: Runtime, prepared: Execution, model):
        """Запам’ятовує потік і контекст для обліку раннього обриву."""
        self.events = _events(request, runtime, prepared, model)
        self.runtime = runtime
        self.prepared = prepared
        self.trace = request.state.trace
        super().__init__(self.events, media_type="text/event-stream",
                         headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    async def __call__(self, scope, receive, send) -> None:
        """Закриває планування і повертає резерв за потоком, що не виконався."""
        try:
            async with aclosing(self.events):
                await super().__call__(scope, receive, send)
        finally:
            await self.runtime.refund_unstarted(self.prepared, self.trace)


async def _events(request: Request, runtime: Runtime, prepared: Execution, model):
    """Передає службові події через обмежену чергу й скасовує роботу при розриві."""
    trace = request.state.trace
    queue = asyncio.Queue(maxsize=32)

    def add_progress(event: dict) -> None:
        """Пропускає лише назви дозволених етапів у доступні місця черги."""
        if event["event"] in PROGRESS and not queue.full():
            queue.put_nowait(event["event"])

    def wake_reader(_task) -> None:
        """Будить читача SSE після термінального результату."""
        with suppress(asyncio.QueueFull):
            queue.put_nowait(None)

    trace.observe = add_progress
    task = asyncio.create_task(runtime.execute(prepared, model, trace))
    task.add_done_callback(wake_reader)
    try:
        yield _sse("progress", {"trace_id": trace.run_id, "stage": "accepted"})
        while not task.done() or not queue.empty():
            try:
                stage = await asyncio.wait_for(queue.get(), 10)
            except TimeoutError:
                yield ": keep-alive\n\n"
                continue
            if stage is None:
                break
            yield _sse("progress", {"trace_id": trace.run_id, "stage": stage})
        response = task.result()
        request.state.outcome = response.answer.status
        yield _sse("answer", response.model_dump(mode="json"))
    except ApiFailure as error:
        request.state.outcome = error.code
        yield _sse("error", error.response(trace.run_id).model_dump(mode="json"))
    except (asyncio.CancelledError, GeneratorExit):
        request.state.outcome = "cancelled"
        raise
    except Exception:
        request.state.outcome = "internal_error"
        yield _sse("error", ErrorResponse(trace_id=trace.run_id, code="internal_error",
                                          message="Не вдалося завершити запит.").model_dump(mode="json"))
    finally:
        trace.observe = None
        if not task.done():
            task.cancel()
        await asyncio.shield(asyncio.gather(task, return_exceptions=True))


def _sse(name: str, payload: dict) -> str:
    """Кодує одну подію SSE, захищаючи framing від переносів у даних."""
    import json

    return f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"


@router.post("/jobs", status_code=202, response_model=JobAccepted)
async def submit_job(body: AskRequest, request: Request, background_tasks: BackgroundTasks, response: Response,
                     owner: Annotated[str, Depends(authorize)], model=Depends(get_model)) -> JobAccepted:
    """Приймає перевірене питання та планує виконання після передачі 202."""
    runtime = get_runtime(request)
    checked = runtime.check(body.question, request.state.trace)
    job = await runtime.jobs.create(owner)
    background_tasks.add_task(_execute_job, runtime, job, checked, model)
    status_url = f"/jobs/{job.job_id}"
    response.headers["Location"] = status_url
    request.state.outcome = "job_accepted"
    return JobAccepted(job_id=job.job_id, status_url=status_url)


async def _execute_job(runtime: Runtime, job: StoredJob, question, model) -> None:
    """Виконує прийняту задачу й фіксує безпечний результат або причину збою."""
    trace, outcome = runtime.obs.trace(), "interrupted"
    try:
        running = await runtime.jobs.transition(job, "running")
        if running is None:
            return
        try:
            prepared = await runtime.prepare(job.owner, question, model, trace)
            response = await runtime.execute(prepared, model, trace)
        except ApiFailure as error:
            outcome = error.code
            await runtime.jobs.transition(running, "failed", error=error.response(trace.run_id))
        except Exception:
            outcome = "internal_error"
            error = ErrorResponse(trace_id=trace.run_id, code=outcome, message="Не вдалося завершити задачу.")
            await runtime.jobs.transition(running, "failed", error=error)
        else:
            saved = await runtime.jobs.transition(running, "succeeded", result=response)
            outcome = response.answer.status if saved is not None else "interrupted"
    except ApiFailure as error:
        outcome = error.code
    finally:
        try:
            await runtime.jobs.release(job)
        finally:
            runtime.obs.finish(trace, outcome, source="job")


@router.get("/jobs/{job_id}", response_model=JobStatus)
async def get_job(job_id: Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")], request: Request,
                  owner: Annotated[str, Depends(authorize)]) -> JobStatus:
    """Повертає статус і безпечний результат тільки власнику задачі."""
    return await get_runtime(request).jobs.get(job_id, owner)


@router.get("/metrics")
async def metrics(request: Request, _owner: Annotated[str, Depends(authorize)]) -> dict:
    """Повертає оператору агрегати без вхідних даних і клієнтських ID."""
    runtime = get_runtime(request)
    return runtime.obs.snapshot(len(runtime.jobs.pending))


@router.get("/health")
async def health(request: Request) -> dict:
    """Перевіряє доступність службового Redis без виклику моделі."""
    try:
        await get_runtime(request).redis.ping()
    except RedisError:
        raise state_unavailable() from None
    return {"status": "ok"}
