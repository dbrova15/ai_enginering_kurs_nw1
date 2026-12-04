"""Фінальні відповіді моделі та локальна перевірка вже виданих доказів."""

import json
from datetime import date
from typing import Literal

from pydantic import Field, ValidationError, model_validator

from hardware_agent.limits import ContractFailure
from hardware_agent.revisions import revision_hints
from hardware_agent.tools.contracts import Evidence
from hardware_rag.documents import StrictRecord

QueryMode = Literal["corpus", "dialogue"]


class Fact(StrictRecord):
    """Значення, яке однаково читають рендерер та оцінювач."""

    value: str | int | float
    unit: str = Field(default="", max_length=32)
    affirmed: bool = True

    @model_validator(mode="after")
    def validate_value(self):
        """Обмежує довжину значення, придатного для показу в одній репліці."""
        if not 1 <= len(str(self.value).strip()) <= 500:
            raise ValueError("Потрібне коротке значення факту")
        return self


class Claim(StrictRecord):
    """Одне твердження з ідентифікаторами доказів поточного запиту."""

    text: str = Field(default="", max_length=2000)
    fact: Fact | None = None
    chunk_ids: list[str] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def validate_representation(self):
        """Вимагає єдине джерело тексту твердження для перевірки й показу."""
        if bool(self.text.strip()) == (self.fact is not None):
            raise ValueError("Потрібне текстове або структуроване твердження")
        return self

    def render(self) -> str:
        """Формує цитоване твердження з полів, які читає оцінювач."""
        if self.fact is None:
            return self.text
        value = f"{self.fact.value} {self.fact.unit}".strip()
        return value if self.fact.affirmed else f"Не {value}"


class RevisionSelection(StrictRecord):
    """Заявлена чинна редакція та докази, з якими її порівнюють."""

    current_chunk_id: str
    comparison_chunk_ids: list[str] = Field(default_factory=list, max_length=8)


class Answer(StrictRecord):
    """Строгий контракт моделі для фактів, уточнень та інших відповідей."""

    status: Literal["answer", "direct", "clarify", "not_found", "unavailable"]
    claims: list[Claim] = Field(default_factory=list, max_length=8)
    message: str = Field(default="", max_length=2400)
    revisions: list[RevisionSelection] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def validate_content(self):
        """Вимагає твердження для фактів або коротке повідомлення для решти."""
        if self.status == "answer":
            if not self.claims or self.message:
                raise ValueError("Фактична відповідь потребує claims")
        elif self.claims or self.revisions or not self.message.strip():
            raise ValueError("Відповідь потребує message")
        return self


def parse_answer(content: str, evidence: dict[str, Evidence], mask) -> Answer:
    """Розбирає JSON, відхиляє невидані ID, маскує захищені значення."""
    text = content.strip()
    if text.startswith("```json") and text.endswith("```"):
        text = text[7:-3].strip()
    try:
        result = Answer.model_validate_json(text)
    except ValidationError:
        raise ContractFailure("invalid_answer") from None
    if any(chunk_id not in evidence for claim in result.claims for chunk_id in claim.chunk_ids):
        raise ContractFailure("unseen_citation")
    for claim in result.claims:
        if claim.fact is None:
            claim.text = mask(claim.text)
        else:
            if isinstance(claim.fact.value, str):
                claim.fact.value = mask(claim.fact.value)
            claim.fact.unit = mask(claim.fact.unit)
    result.message = mask(result.message)
    return result


def check_outcome(answer: Answer, messages: list[dict], evidence: dict[str, Evidence],
                  as_of: date, feedback_intent: bool, *, mode: QueryMode = "dialogue") -> Answer:
    """Перевіряє статус за виконаними діями й відхиляє суперечливу чинність."""
    results = [json.loads(item["content"]) for item in messages if item["role"] == "tool"]
    statuses = {result["status"] for result in results}
    if mode == "corpus" and answer.status == "direct" and not feedback_intent:
        raise ContractFailure("corpus_evidence_required")
    if answer.status == "direct" and feedback_intent and not statuses.intersection({"recorded", "blocked"}):
        raise ContractFailure("feedback_outcome_required")
    if answer.status == "unavailable" and "unavailable" not in statuses:
        raise ContractFailure("tool_error_required")
    if not results and answer.status == "not_found" and not feedback_intent:
        raise ContractFailure("read_required")
    if answer.status == "direct" and results and not feedback_intent:
        raise ContractFailure("direct_after_tool")
    hints = revision_hints(list(evidence.values()), as_of)
    cited = {chunk_id for claim in answer.claims for chunk_id in claim.chunk_ids}
    relevant = [hint for hint in hints if cited.intersection(hint["chunk_ids"])]
    if answer.status == "not_found" and len(hints) == 1:
        relevant = hints
    if any(hint["status"] != "effective" for hint in relevant):
        return Answer(status="not_found", message="Чинність редакцій неможливо однозначно визначити.")
    if answer.status == "answer":
        _check_revision_selection(answer, relevant, cited)
    return answer


def _check_revision_selection(answer: Answer, hints: list[dict], cited: set[str]) -> None:
    """Звіряє ролі редакцій, групу джерела та цитати в самих твердженнях."""
    selection = {item.current_chunk_id: item for item in answer.revisions}
    if len(selection) != len(answer.revisions) or set(selection) - {h["current_chunk_id"] for h in hints}:
        raise ContractFailure("invalid_revision_selection")
    for hint in hints:
        current = hint["current_chunk_id"]
        if current not in selection:
            raise ContractFailure("revision_selection_required")
        compared = selection[current].comparison_chunk_ids
        roles = {current, *compared}
        group = set(hint["chunk_ids"])
        previous = hint["previous_chunk_id"]
        if len(roles) != len(compared) + 1 or not roles <= cited or not roles <= group:
            raise ContractFailure("invalid_revision_selection")
        if (previous and previous not in compared) or cited.intersection(group) != roles:
            raise ContractFailure("invalid_revision_selection")
        if any(roles.intersection(claim.chunk_ids) and (
            len(roles.intersection(claim.chunk_ids)) > 1 or claim.fact is None or not claim.fact.affirmed
        ) for claim in answer.claims):
            raise ContractFailure("invalid_revision_selection")
