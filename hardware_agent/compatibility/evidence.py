"""Перевіряє текстову опору, застосовність та одиниці фактів I²C."""

import re
import unicodedata
from dataclasses import dataclass
from math import isclose

from hardware_agent.tools.contracts import Evidence

from .contracts import Extraction, Fact, Parameter

# Коефіцієнти приводять порівняння до V, кГц, нс і мА.
UNITS = {
    "V": ("V", 1, r"v|в"), "mV": ("V", .001, r"mv|мв"),
    "kHz": ("kHz", 1, r"khz|кгц|kbit/s|кбіт/с"), "MHz": ("kHz", 1000, r"mhz|мгц"),
    "Hz": ("kHz", .001, r"hz|гц"), "ns": ("ns", 1, r"ns|нс"), "us": ("ns", 1000, r"μs|us|мкс"),
    "mA": ("mA", 1, r"ma|ма"), "uA": ("mA", .001, r"μa|ua|мка"),
    "VDD": ("V", 1, r"v\s*dd"),
    "ohm": ("ohm", 1, r"ω|ohms?|ом"), "kohm": ("ohm", 1000, r"kω|kohms?|ком"),
    "pF": ("pF", 1, r"pf|пф"), "nF": ("pF", 1000, r"nf|нф"),
}
NUMBER = r"(?<![\w.,−-])[−-]?\d+(?:[.,]\d+)?"
LABELS = {
    "controller": r"controller|master|контролер|ведуч", "target": r"target|slave|підлегл",
    "open_drain": r"open.drain|відкрит\w* стік", "seven_bit": r"7\s*[- ]?\s*(?:bit|біт)",
    "programmable_address": r"(?:programmable|configurable|selectable|програмован\w*) (?:i2c )?(?:slave |target )?address",
    "address": r"fixed .*address|hardware .*address|фіксован\w*.*адрес", "sda": r"sda", "scl": r"scl",
    "supply_min": r"supply min|minimum (?:operating )?supply|vdd min",
    "supply_max": r"supply max|maximum (?:operating )?supply|vdd max",
    "signal_max": r"signal max|input voltage max|maximum (?:operating )?input voltage",
    "vih": r"v\s*ih|high.level input", "vil": r"v\s*il|low.level input",
    "vol": r"v\s*ol|low.level output", "sink": r"i\s*ol|sink current",
    "speed": r"max\w* (?:i2c )?(?:speed|frequency)|(?:max )?f\s*scl|standard.mode|fast.mode|up to",
    "min_speed": r"minimum (?:i2c )?(?:speed|frequency)|min speed|fixed\s*(?:i2c )?(?:speed|frequency)",
    "rise": r"rise time|t\s*r\b", "bidirectional": r"bidirectional|двонапрямн",
    "i2c_translation": r"i[2²]c.*(?:translat|shift)|(?:translat|shift).*i[2²]c",
    "adapter_low_min": r"low side min|low.side.*minimum|vcca min",
    "adapter_low_max": r"low side max|low.side.*maximum|vcca max",
    "adapter_high_min": r"high side min|high.side.*minimum|vccb min",
    "adapter_high_max": r"high side max|high.side.*maximum|vccb max",
}
FLAGS = {"controller", "target", "open_drain", "seven_bit", "programmable_address", "bidirectional",
         "i2c_translation"}
TEXT_VALUES = {"sda", "scl", "address"}
FREQUENCIES = {"speed", "min_speed"}
NEGATION = re.compile(r"\b(?:no|not|unsupported|без|не)\b", re.IGNORECASE)
DENIED_CAPABILITY = re.compile(r"not supported|unsupported|does not support|not available|no support|не підтрим", re.IGNORECASE)
ABSOLUTE_MAX = re.compile(r"absolute max|abs\.? max|допустим\w* граничн", re.IGNORECASE)
OPERATING = re.compile(r"recommended operating|operating conditions|гарантован\w* робоч", re.IGNORECASE)
I2C_CONTEXT = re.compile(r"\bi[2²]c\b|\bsda\b|\bscl\b")
ADAPTER_SHARED = re.compile(r"both sides|both ports|обох бок|обох сторон")


def folded(text: str) -> str:
    """Зводить пробіли, індекси й регістр, зберігаючи зміст цитати."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def names(text: str, model: str) -> bool:
    """Зіставляє повне позначення без підміни близьким номером моделі."""
    name = re.escape(folded(model))
    return bool(re.search(rf"(?<![\w-]){name}(?![\w-])", folded(text)))


def stated_number(text: str, value: float, units: tuple[str, ...], expected_unit: str) -> bool:
    """Звіряє число з одиницею та перевіряє еквівалентні масштаби."""
    expected = value * UNITS[expected_unit][1]
    return any(isclose(number, expected) for unit in units for number in _numbers(text, unit))


def _numbers(text: str, unit: str) -> set[float]:
    """Повертає різні значення із заданою одиницею в спільному масштабі."""
    _, factor, spelling = UNITS[unit]
    pattern = rf"({NUMBER})\s*(?:[×*]\s*)?(?:{spelling})(?!\w)"
    return {float(token.replace(",", ".").replace("−", "-")) * factor for token in re.findall(pattern, folded(text))}


@dataclass(frozen=True)
class VerifiedFact:
    """Прив’язане до цитати нормалізоване значення параметра."""

    value: str | float | bool
    chunk_ids: tuple[str, ...]
    at_vol_v: float | None = None


def _identity(extraction: Extraction, revision: str | None, hit: Evidence, fact: Fact, proof: Evidence | None) -> bool:
    """Вимагає модель і ревізію в джерелі цієї характеристики."""
    applies = hit.source.title
    if proof is not None and fact.identity_quote and folded(fact.identity_quote) in folded(proof.text):
        applies += " " + fact.identity_quote
    if not names(applies, extraction.model) and not names(fact.quote, extraction.model):
        return False
    revision_text = f"{applies} {fact.quote}"
    return revision is None or names(revision_text, revision)


def _value(fact: Fact, supply: float | None) -> str | float | bool | None:
    """Зіставляє мітку, значення, полярність і умови роботи з цитатою."""
    text = folded(fact.quote)
    if not re.search(LABELS[fact.parameter], text) or ABSOLUTE_MAX.search(text):
        return None
    if fact.parameter in FLAGS:
        if not I2C_CONTEXT.search(text):
            return None
        if fact.parameter == "programmable_address" and not re.search(LABELS["seven_bit"], text):
            return None
        if fact.value is True and not NEGATION.search(text):
            return True
        if fact.value is False and DENIED_CAPABILITY.search(text):
            return False
        return None
    if fact.parameter in TEXT_VALUES:
        if fact.parameter == "address" and not (I2C_CONTEXT.search(text) and re.search(LABELS["seven_bit"], text)):
            return None
        if fact.parameter in {"sda", "scl"} and re.search(r"\bsda\b.*\bscl\b|\bscl\b.*\bsda\b", text):
            return None
        return fact.value if isinstance(fact.value, str) and names(text, fact.value) and not NEGATION.search(text) else None
    expected = "kHz" if fact.parameter in FREQUENCIES else {"rise": "ns", "sink": "mA"}.get(fact.parameter, "V")
    if type(fact.value) not in (int, float) or not fact.unit or UNITS[fact.unit][0] != expected:
        return None
    values = _numbers(text, fact.unit)
    if len(values) != 1 or not isclose(next(iter(values)), fact.value * UNITS[fact.unit][1]):
        return None
    if NEGATION.search(text):
        return None
    if fact.at_supply_v is not None and (supply is None or not isclose(fact.at_supply_v, supply)
                                        or not stated_number(text, supply, ("V", "mV"), "V")):
        return None
    if fact.unit == "VDD":
        return fact.value * supply if supply is not None else None
    return fact.value * UNITS[fact.unit][1]


def _in_absolute_section(text: str, quote: str) -> bool:
    """Виявляє заголовок абсолютних меж, який передує вирізаному рядку таблиці."""
    normalized = folded(text)
    position = normalized.find(folded(quote))
    prefix = normalized[:position]
    absolute = list(ABSOLUTE_MAX.finditer(prefix))
    operating = list(OPERATING.finditer(prefix))
    return bool(absolute and (not operating or absolute[-1].start() > operating[-1].start()))


def verified(extraction: Extraction, revision: str | None, supply: float | None,
             evidence: dict[str, Evidence], *, adapter: bool = False
             ) -> tuple[dict[Parameter, VerifiedFact], dict[Parameter, tuple[str, ...]], set[str]]:
    """Повертає підтверджені факти, суперечності та коди відхилень."""
    candidates: dict[Parameter, list[VerifiedFact]] = {}
    rejected: set[str] = set()
    for fact in extraction.facts:
        hit = evidence.get(fact.chunk_id)
        proof = evidence.get(fact.identity_chunk_id) if fact.identity_chunk_id else None
        if hit is None or (fact.identity_chunk_id and proof is None):
            rejected.add("unseen_citation")
            continue
        if proof is not None and (proof.doc_id != hit.doc_id or proof.source.source_id != hit.source.source_id):
            rejected.add("wrong_identity_source")
            continue
        if not _identity(extraction, revision, hit, fact, proof):
            rejected.add("wrong_component")
            continue
        if folded(fact.quote) not in folded(hit.text):
            rejected.add("quote_mismatch")
            continue
        if _in_absolute_section(hit.text, fact.quote):
            rejected.add("absolute_maximum")
            continue
        if adapter and fact.parameter in {"vih", "vil", "vol", "rise", "sink"} and not ADAPTER_SHARED.search(folded(fact.quote)):
            rejected.add("adapter_side_unverified")
            continue
        value = _value(fact, supply)
        if value is None or (fact.parameter == "sink" and (fact.at_vol_v is None or
                             not stated_number(fact.quote, fact.at_vol_v, ("V", "mV"), "V"))):
            rejected.add("unsupported_value")
            continue
        ids = (hit.chunk_id,) if proof is None else (hit.chunk_id, proof.chunk_id)
        candidates.setdefault(fact.parameter, []).append(VerifiedFact(value, ids, fact.at_vol_v))
    confirmed, conflicts = {}, {}
    for parameter, facts in candidates.items():
        identities = {(item.value, item.at_vol_v) for item in facts}
        if len(identities) == 1:
            confirmed[parameter] = facts[0]
        else:
            conflicts[parameter] = tuple(dict.fromkeys(key for fact in facts for key in fact.chunk_ids))
    return confirmed, conflicts, rejected
