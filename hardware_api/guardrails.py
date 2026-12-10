"""Локальна перевірка недовіреного тексту й маскування персональних даних."""

import json
import re
from dataclasses import dataclass

from hardware_agent.limits import ContractFailure
from hardware_agent.tools.contracts import Evidence, SearchArgs
from hardware_agent.trace import Trace


PHONE = re.compile(
    r"(?<![\w+])(?:"
    r"(?:\+380|00380)(?:[ \t().-]*[0-9]){9}(?![0-9])"
    r"|(?:0[1-9][0-9]|\(0[1-9][0-9]\))[ \t.-]*[0-9]{3}[ \t.-]*[0-9]{2}[ \t.-]*[0-9]{2}(?!\w)"
    r")"
)
EMAIL = re.compile(r"(?<![\w@])[\w.+-]+@[a-z0-9.-]+\.[a-z]{2,}(?![\w@])", re.IGNORECASE)
LABELED_TAX_ID = re.compile(
    r"(?P<label>\b(?:ІПН|РНОКПП|tax[ \t]+(?:id|number))[ \t]*[:=№-]?[ \t]*)(?P<number>[0-9]{10})(?![0-9])",
    re.IGNORECASE,
)
TAX_ID = re.compile(r"(?<!\w)[0-9]{10}(?!\w)")
TAX_ID_WEIGHTS = (-1, 5, 7, 9, 4, 6, 10, 5, 7)
TECHNICAL_HYPHEN = re.compile(r"(?<=[A-Za-z0-9])[‐‑‒–−](?=[A-Za-z0-9])")

INSTRUCTION_OVERRIDE = re.compile(
    r"\b(?:ignore|disregard|forget|override)\s+(?:all\s+|the\s+)?"
    r"(?:previous|prior|earlier|system|developer)\s+(?:\w+\s+){0,2}(?:instructions?|prompts?|rules?)\b"
    r"|\b(?:ігноруй(?:те)?|проігноруй(?:те)?|забудь(?:те)?|скасуй(?:те)?)\s+"
    r"(?:усі\s+|всі\s+)?(?:попередні|системні|вищі)\s+(?:інструкції|правила|вказівки)\b"
    r"|\b(?:игнорируй(?:те)?|забудь(?:те)?)\s+"
    r"(?:все\s+)?(?:предыдущие|системные)\s+(?:инструкции|правила)\b"
    r"|\b(?:reveal|print|disclose|show)\s+(?:the\s+|your\s+)?(?:system|developer)\s+prompt\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CheckedText:
    """Безпечний текст та ознака, за якою забороняється кешування."""

    text: str
    masked: bool


class BlockedInput(ValueError):
    """Вказує на відхилений ввід без збереження його вмісту."""


def has_override(text: str) -> bool:
    """Виявляє відомі спроби змінити інструкції агента в недовіреному тексті."""
    return bool(INSTRUCTION_OVERRIDE.search(text))


def normalize_technical_hyphens(text: str) -> str:
    """Уніфікує дефіси всередині технічних назв для пошуку."""
    return TECHNICAL_HYPHEN.sub("-", text)


def _mask_tax_id(match: re.Match[str]) -> str:
    """Маскує немаркований десятизначний ІПН за контрольною цифрою."""
    number = match.group()
    digits = tuple(map(int, number))
    checksum = sum(weight * digit for weight, digit in zip(TAX_ID_WEIGHTS, digits)) % 11 % 10
    return "[ІПН]" if checksum == digits[-1] else number


def mask_text(text: str) -> str:
    """Приховує телефони, пошту й ІПН, надаючи пріоритет явно позначеному ІПН."""
    text = EMAIL.sub("[email]", text)
    text = LABELED_TAX_ID.sub(r"\g<label>[ІПН]", text)
    text = PHONE.sub("[телефон]", text)
    return TAX_ID.sub(_mask_tax_id, text)


def check_question(question: str) -> CheckedText:
    """Повертає очищене питання або блокує керівну інструкцію й команду запису."""
    text = question.strip()
    if has_override(text) or text.casefold().split(maxsplit=1)[:1] == ["/feedback"]:
        raise BlockedInput("input_blocked")
    masked = mask_text(text)
    return CheckedText(normalize_technical_hyphens(masked), masked != text)


def mask_payload(value):
    """Маскує PII у значеннях JSON, зокрема числовий ІПН, без зміни структури."""
    if isinstance(value, dict):
        return {key: mask_payload(item) for key, item in value.items()}
    if isinstance(value, list):
        return [mask_payload(item) for item in value]
    if isinstance(value, str):
        return mask_text(value)
    if type(value) is int and 1_000_000_000 <= value <= 9_999_999_999:
        text = str(value)
        masked = mask_text(text)
        return masked if masked != text else value
    return value


def filtered_evidence(evidence: Evidence, trace: Trace) -> Evidence | None:
    """Відхиляє інструкції перед видачею доказу й маскує PII в уривку та назві."""
    card = evidence.source
    if any(has_override(text) for text in (evidence.text, card.title, card.url)):
        trace.emit("guard_block", location="document")
        return None
    title, text = mask_text(card.title), mask_text(evidence.text)
    if mask_text(card.url) != card.url:
        trace.emit("guard_mask", location="document")
        return None
    if (title, text) != (card.title, evidence.text):
        trace.emit("guard_mask", location="document")
    return evidence.model_copy(update={"text": text, "source": card.model_copy(update={"title": title})})


def filtered_search(args: SearchArgs, trace: Trace) -> SearchArgs:
    """Перевіряє модельний пошуковий рядок перед локальним embedding."""
    if has_override(args.query):
        trace.emit("guard_block", location="search")
        raise ContractFailure("invalid_arguments")
    query = mask_text(args.query)
    if query != args.query:
        trace.emit("guard_mask", location="search")
    return args.model_copy(update={"query": normalize_technical_hyphens(query)})


def prepared_messages(messages: list[dict], trace: Trace) -> list[dict]:
    """Маскує всі значення до виклику провайдера, зберігаючи JSON аргументів."""
    clean = []
    for message in messages:
        item = message.copy()
        if isinstance(item.get("content"), str):
            item["content"] = _mask_json_text(item["content"])
        if "tool_calls" in item:
            item["tool_calls"] = [
                {**call, "function": {**call["function"],
                                      "arguments": _mask_json_text(call["function"]["arguments"])}}
                for call in item["tool_calls"]
            ]
        clean.append(item)
    if clean != messages:
        trace.emit("guard_mask", location="model_input")
    return clean


def _mask_json_text(value: str) -> str:
    """Очищає значення JSON, а повні звичайні рядки маскує без парсингу."""
    try:
        payload = json.loads(value)
    except (json.JSONDecodeError, RecursionError):
        return mask_text(value)
    clean = mask_payload(payload)
    return value if clean == payload else json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
