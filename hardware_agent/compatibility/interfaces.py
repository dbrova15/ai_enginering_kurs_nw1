"""Перевіряє розбіжність між зафіксованим SPI-модулем і потрібною шиною I²C."""

import re

from hardware_agent.tools.contracts import Evidence

from .contracts import Check, Request, Result
from .evidence import folded, names

# Висновок стосується плати, для якої режим SPI явно зберігають.
FIXED_SPI = re.compile(r"(?<!не )(?<!not )(?<!don't )(?<!don’t )\b"
                       r"(?:залиша\w*|залишит\w*|лиша\w*|keep|remain\w*)\s+"
                       r"(?:(?:в|у) режимі\s+|in\s+)?spi\b|\bspi.only\b")
SPI_PINS = re.compile(r"\b(?:вход\w* spi|spi (?:input|pin)\w*)\s*:\s*cs\s*,\s*sck\s*,\s*mosi\b")
I2C_VARIANT = re.compile(r"\b(?:версі\w*(?: плати)? з i2c інтерфейсом|i2c (?:version|variant))\b")
I2C_CONTROLLER = re.compile(r"\bi2c controller\b")


def check_fixed_spi(request: Request, question: str, article: str, profile,
                    evidence: dict[str, Evidence]) -> Result | None:
    """Повертає несумісність за фіксованого режиму й документованих входів SPI."""
    if request.adaptation != "direct_only" or not FIXED_SPI.search(folded(question)):
        return None
    target, controller = request.target, request.controller
    pins = next((hit for hit in evidence.values() if hit.source.title == article
                 and names(article, target.name) and SPI_PINS.search(folded(hit.text))), None)
    if pins is None:
        return None
    checks = [Check(f"{target.name} · фіксована SPI-версія", "blocked",
                    "CS, SCK і MOSI належать SPI. Контролер I²C очікує обмін через SDA та SCL "
                    "з адресацією і підтвердженням відповідача. За заданої конфігурації пряме підключення не працюватиме.",
                    (pins.chunk_id,))]
    supported = next((hit for hit in evidence.values() if names(hit.source.title, controller.name)
                      and I2C_CONTROLLER.search(folded(hit.text))), None)
    if supported is not None:
        checks.insert(0, Check(f"{controller.name} · I²C", "pass", "підтримує I²C", (supported.chunk_id,)))
    alternate = _other_version(profile, pins)
    if alternate is not None:
        evidence[alternate.chunk_id] = alternate
        checks.append(Check(f"{target.name} · інша версія плати", "pass",
                            "Стаття згадує окрему I²C-версію. Висновок стосується вказаного SPI-модуля.",
                            (alternate.chunk_id,)))
    return Result("completed", "Заданий модуль залишається в режимі SPI, а підключення має бути через I²C.",
                  "incompatible", checks)


def _other_version(profile, pins: Evidence) -> Evidence | None:
    """Шукає згадку іншого варіанта лише в дозволеній копії тієї самої статті."""
    for chunk in getattr(profile, "chunks", ()):
        if chunk.document_id != pins.doc_id or not I2C_VARIANT.search(folded(chunk.text)):
            continue
        alias = next((alias for alias in chunk.aliases if alias.source_id == pins.source.source_id), None)
        if alias is not None:
            has_pages = alias == chunk.aliases[0] and alias.format == "pdf"
            return Evidence(chunk_id=chunk.chunk_id, doc_id=chunk.document_id, text=profile.mask(chunk.text),
                            source=pins.source, page_start=chunk.page_start if has_pages else None,
                            page_end=chunk.page_end if has_pages else None)
    return None
