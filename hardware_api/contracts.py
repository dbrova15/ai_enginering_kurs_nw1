"""Pydantic-контракти HTTP, SSE та даних для клієнта."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from hardware_agent.answers import Answer


class Record(BaseModel):
    """Спільні строгі правила для транспортних моделей."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class AskRequest(Record):
    """Приймає обмежений за довжиною текст питання до корпусу."""

    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class HistoryExchange(AskRequest):
    """Недовірена пара реплік без посилань на докази або стан інструментів."""

    answer: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1200)]


class StreamAskRequest(AskRequest):
    """Додає вибір провайдера й обмежену історію браузерної сесії."""

    provider: Literal["ollama", "openai", "openrouter"] | None = None
    history: list[HistoryExchange] = Field(default_factory=list, max_length=6)


class Citation(Record):
    """Видає лише дозволені метадані доказу, на який є посилання."""

    chunk_id: str
    title: str
    url: str
    page: int | None = None


class AnswerBody(Record):
    """Перевірені твердження агента та їхні дозволені цитати."""

    answer: Answer
    citations: list[Citation] = Field(default_factory=list)
    partial: bool = False


class AskResponse(AnswerBody):
    """Додає ID поточного запиту й ознаку звернення до кешу."""

    trace_id: str
    cached: bool = False


class ErrorResponse(Record):
    """Описує безпечну помилку без сирих даних користувача чи провайдера."""

    trace_id: str
    code: str
    message: str


class JobAccepted(Record):
    """Повертає ID прийнятої задачі та маршрут для опитування."""

    job_id: str
    status_url: str


class JobStatus(Record):
    """Показує власнику поточний стан і дозволений термінальний результат."""

    job_id: str
    status: Literal["queued", "running", "succeeded", "failed", "interrupted"]
    result: AskResponse | None = None
    error: ErrorResponse | None = None


class ApiFailure(Exception):
    """Передає стабільний код, HTTP-статус і необов’язковий час повтору."""

    def __init__(self, status: int, code: str, message: str, *, retry_after: int | None = None):
        """Зберігає тільки довірені значення, придатні для відповіді."""
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after

    def response(self, trace_id: str) -> ErrorResponse:
        """Формує той самий payload для HTTP, SSE та фонових задач."""
        return ErrorResponse(trace_id=trace_id, code=self.code, message=self.message)
