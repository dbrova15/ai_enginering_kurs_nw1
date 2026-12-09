"""Строгі аргументи й результати на межах інструментів HW3."""

from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from hardware_rag.artifacts import digest, read_json, text_digest
from hardware_rag.documents import StrictRecord

SourceId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")]
ReplyId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
ToolName = Literal["search_corpus", "get_source_metadata", "submit_feedback"]


class SearchArgs(StrictRecord):
    """Вузький retrieval-запит та опційні фільтри ДЗ2."""

    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    language: Literal["uk", "en", "ru"] | None = None
    document_format: Literal["html", "pdf"] | None = None


class MetadataArgs(StrictRecord):
    """Запит на конкретну копію за ID з дозволеного алфавіту."""

    source_id: SourceId


class FeedbackArgs(StrictRecord):
    """Відгук для однієї відповіді поточного діалогу."""

    reply_id: ReplyId
    rating: int | None = Field(default=None, ge=1, le=5)
    correction: ShortText | None = None

    @model_validator(mode="after")
    def require_feedback(self):
        """Повертає нормалізовані дані за наявності оцінки або виправлення."""
        if self.rating is None and self.correction is None:
            raise ValueError("Потрібна оцінка або виправлення")
        return self


class SourceCard(StrictRecord):
    """Метадані дозволеної копії, без локальних шляхів чи сирих записів."""

    source_id: SourceId
    title: str = Field(min_length=1, max_length=500)
    url: str = Field(pattern=r"^https?://[^ \x00-\x1f]+$", max_length=2048)
    published_at: str | None = None
    document_version: str | None = None
    document_family: str | None = None
    effective_from: str | None = None

    @model_validator(mode="after")
    def check_effective_date(self):
        """Відхиляє неіснуючу дату або значення поза форматом YYYY-MM-DD."""
        if self.effective_from and date.fromisoformat(self.effective_from).isoformat() != self.effective_from:
            raise ValueError("Некоректна дата чинності")
        return self


class Evidence(StrictRecord):
    """Уривок або картка, які фактично передаються моделі."""

    chunk_id: str = Field(min_length=1, max_length=160)
    doc_id: str = Field(min_length=1, max_length=160)
    text: str = Field(min_length=1, max_length=12000)
    source: SourceCard
    page_start: int | None = Field(default=None, ge=1)
    page_end: int | None = Field(default=None, ge=1)


class SearchTimings(StrictRecord):
    """Тривалості та лічильники локального пошуку без вмісту запиту."""

    search_ms: float = Field(ge=0)
    rerank_ms: float | None = Field(default=None, ge=0)
    embedding_calls: int = Field(default=0, ge=0)
    rerank_candidates: int = Field(default=0, ge=0)


class SearchResult(StrictRecord):
    """Обмежений список результатів retrieval."""

    hits: list[Evidence] = Field(max_length=20)
    timings: SearchTimings | None = None


class MetadataResult(StrictRecord):
    """Єдина форма дозволеної картки чи безпечної відмови MCP."""

    status: Literal["ok", "access_denied", "invalid_arguments"]
    card: SourceCard | None = None

    @model_validator(mode="after")
    def match_status(self):
        """Вимагає картку тільки в успішній відповіді."""
        if (self.status == "ok") != (self.card is not None):
            raise ValueError("Статус MCP суперечить даним")
        return self


class ActionResult(StrictRecord):
    """Статус запису для моделі без ідентифікатора операції відновлення."""

    status: Literal["recorded", "blocked"]
    feedback_id: ReplyId | None = None


ARGUMENTS = {"search_corpus": SearchArgs, "get_source_metadata": MetadataArgs, "submit_feedback": FeedbackArgs}


def load_prompts(directory: Path, contract_directory: Path | None = None) -> tuple[str, list[dict], dict]:
    """Читає промпт і описи та додає JSON Schema з версійного файла."""
    system = (directory / "system.txt").read_text(encoding="utf-8")
    contract = contract_directory or directory
    schemas = read_json(contract / "schemas.json")
    descriptions = read_json(contract / "tools.json")
    if schemas.keys() != ARGUMENTS.keys() or descriptions.keys() != ARGUMENTS.keys():
        raise ValueError("Промпт і реєстр інструментів не узгоджені")
    tools = [{"type": "function", "function": {
        "name": name, "description": descriptions[name], "parameters": schemas[name],
    }} for name in ARGUMENTS]
    return system, tools, {"version": directory.name, "contract_version": contract.name,
                           "system_sha256": text_digest(system),
                           "tools_sha256": digest(tools)}
