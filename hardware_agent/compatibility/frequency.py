"""Перевіряє фіксовану частоту шини за таблицею точного I²C-відповідача."""

import re

from hardware_agent.tools.contracts import Evidence

from .contracts import Check, Request, Result
from .evidence import folded, names
from .level_shift import Datasheet, Match

# Межа Fast-mode належить таблиці I²C тієї самої сторінки документа.
I2C_TABLE = r"\b(?:I2C\s+characteristics|Fast[\s-]+mode\s+I2C)\b"
FAST_MODE_LIMITS = (
    r"\b(\d+(?:[.,]\d+)?)\s*kHz\s+maximum\s+I2C\s+fast[\s-]+mode\s+clock\b",
    r"\bI2C\s+fast[\s-]+mode\s+maximum\s+(?:(?:clock\s+(?:speed|frequency)|clock|frequency|speed)\s+)"
    r"of\s+(\d+(?:[.,]\d+)?)\s*kHz\b",
)
# Для пристрою з вищим режимом межа звичайного Fast-mode сама по собі недостатня.
HIGHER_MODE = r"\b(?:fast[ -]+mode(?:[ -]+plus|\s*\+)|high[ -]+speed[ -]+mode|ultra[ -]+fast[ -]+mode|fm\+)(?!\w)"
FIXED_CLOCK = re.compile(r"\b(?:фіксован\w*|fixed(?: at)?)\s+\d+(?:[.,]\d+)?\s*(?:кгц|мгц|khz|mhz)\b"
                         r"|\b(?:знижувати|зменшувати)\b[^.!?]{0,60}\b(?:заборонено|не можна)\b")
CONTROLLER_LIMIT = re.compile(r"\bup to (\d+(?:[.,]\d+)?)\s*kbit/s\s*"
                               r"\(constrained by (?:scl and sda|sda and scl) pull.up strength\)")
# Максимум програмної реалізації діє лише для явно обраної реалізації.
SOFTWARE_CONTEXT = (r"\bI2C\s+(?:interface|controller)\b[^.!?]{0,100}"
                    r"\b(?:software|bit[ -]bang(?:ing)?)\b[^.!?]{0,110}")
SOFTWARE_LIMIT = SOFTWARE_CONTEXT + (r"\b(?:max(?:imum)?(?:\s+(?:clock|frequency|speed))*\s+(?:of\s+)?|up to\s+)"
                                    r"(\d+(?:[.,]\d+)?)\s*kHz\b")
SOFTWARE_LIMIT_SUFFIX = SOFTWARE_CONTEXT + r"(?<![\w.,])(\d+(?:[.,]\d+)?)\s*kHz\s+(?:at (?:a |the )?maximum|max(?:imum)?)\b"
SOFTWARE_SCOPE = re.compile(
    r"\b(?:software|bit[ -]bang(?:ing)?|програмн\w*\s+реалізаці\w*)\b"
    r"|\bреалізаці\w*\s+i2c\b[^.!?]{0,160}\b(?:розділ\w*\s+)?i2c interface\b"
)


def check_fixed_clock(request: Request, question: str, profile, controller_hits: dict[str, Evidence],
                      evidence: dict[str, Evidence]) -> Result | None:
    """Зіставляє фіксовану частоту з межею вибраної реалізації або відповідача."""
    speed = request.speed_khz
    if speed is None or request.speed_selectable or not getattr(profile, "chunks", ()) or not FIXED_CLOCK.search(folded(question)):
        return None
    if SOFTWARE_SCOPE.search(folded(question)):
        failure = _software_clock(request, profile, evidence)
        if failure is not None:
            return failure
    book = Datasheet(request.target, profile, {})
    limit = _fast_mode_limit(book)
    if limit is None:
        return None
    maximum, bound = limit
    if speed <= maximum or book.find(HIGHER_MODE) is not None:
        return None

    hit = bound.evidence
    evidence[hit.chunk_id] = hit
    checks = [Check(f"{request.target.name} · межа I²C Fast-mode", "blocked",
                    f"Максимум {maximum:g} кГц. Задані {speed:g} кГц перевищують цю межу.",
                    (hit.chunk_id,))]
    controller = _controller_bound(request.controller.name, controller_hits)
    if controller is not None:
        checks.insert(0, controller)
    return Result("completed", f"Пара несумісна на фіксованій частоті SCL {speed:g} кГц. "
                  "Зниження частоти змінює задану умову.", "incompatible", checks)


def _fast_mode_limit(book: Datasheet) -> tuple[float, Match] | None:
    """Звіряє варіанти формулювання верхньої межі з таблицею на тій самій сторінці."""
    matches = [match for pattern in FAST_MODE_LIMITS if (match := book.find(pattern, heading=I2C_TABLE))]
    maxima = {float(match.groups[0].replace(",", ".")) for match in matches}
    if len(maxima) != 1:
        return None
    return next(iter(maxima)), matches[0]


def _software_clock(request: Request, profile, evidence: dict[str, Evidence]) -> Result | None:
    """Зберігає причину на боці контролера й довідкову межу відповідача, коли її задокументовано."""
    selected: dict[str, Evidence] = {}
    name = re.escape(folded(request.controller.name))
    subject = (rf"(?<![\w-]){name}(?![\w-])\s+"
               r"(?:has|provides|supports|implements|integrates)\b[^.!?]{0,70}\bi2c\b")
    controller = Datasheet(request.controller, profile, selected, subject=subject)
    bounds = [match for pattern in (SOFTWARE_LIMIT, SOFTWARE_LIMIT_SUFFIX) if (match := controller.find(pattern))]
    maxima = {float(match.groups[0].replace(",", ".")) for match in bounds}
    if len(maxima) != 1:
        return None
    maximum = next(iter(maxima))
    speed = request.speed_khz
    if speed <= maximum:
        return None
    refs = dict.fromkeys(cid for match in bounds
                         for cid in (match.evidence.chunk_id, controller.subject_reference(match.evidence)) if cid)
    checks = [Check(f"{request.controller.name} · програмна реалізація I²C", "blocked",
                    f"Максимум {maximum:g} кГц. Задані {speed:g} кГц перевищують цю межу.",
                    tuple(refs))]
    target = Datasheet(request.target, profile, selected)
    if limit := _fast_mode_limit(target):
        maximum, bound = limit
        checks.append(Check(f"{request.target.name} · межа I²C Fast-mode",
                            "pass",
                            f"Документовано максимум {maximum:g} кГц для Fast-mode за умов таблиці.",
                            (bound.evidence.chunk_id,)))
    evidence.update(selected)
    return Result("completed", f"Задана реалізація контролера не забезпечує фіксовані {speed:g} кГц.",
                  "incompatible", checks)


def _controller_bound(model: str, hits: dict[str, Evidence]) -> Check | None:
    """Зберігає застереження контролера про підтягування з того самого уривка, що й швидкість."""
    for hit in hits.values():
        wording = folded(hit.text)
        if not names(hit.source.title, model) or not re.search(r"\bi2c (?:controller|peripheral)\b", wording):
            continue
        bound = CONTROLLER_LIMIT.search(wording)
        if bound:
            return Check(f"{model} · документована швидкість I²C", "pass",
                         f"До {bound[1]} кбіт/с залежно від сили підтягування SDA і SCL.",
                         (hit.chunk_id,))
    return None
