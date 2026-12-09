"""Звіряє явно вказані моделі, ролі та параметри I²C з текстом запиту."""

import re
from collections.abc import Iterable

from .contracts import Bus, Device, Request
from .evidence import folded, names

_MODEL = re.compile(r"\b(?=[a-z0-9-]*[a-z])(?=[a-z0-9-]*\d)[a-z0-9]+(?:-[a-z0-9]+)*\b", re.I)
_MODEL_WORD = r"(?:[A-Za-z][A-Za-z0-9-]*|\d+[A-Za-z][A-Za-z0-9-]*)"
_NUMERIC_SUFFIX = r"\d+(?:\.\d+)*"
_TRAILING_NUMBER = re.compile(rf"[ \t]+{_NUMERIC_SUFFIX}$")
_MODEL_PHRASE = re.compile(
    rf"(?<![\w-]){_MODEL_WORD}(?:[ \t]+{_MODEL_WORD}){{0,2}}"
    rf"(?:[ \t]+{_NUMERIC_SUFFIX}|(?<=\d)\.\d+)?(?![\w-])"
)
_QUOTED = re.compile(r'«[^»]*»|“[^”]*”|"[^"]*"')
_BOUNDARY = re.compile(r"[!?;]|\.(?!\d)")
_CLAUSE = re.compile(r",(?!\d)|[!?;]|\.(?!\d)")
_SPI_VARIANT = re.compile(r"\bSPI[-\s]+(?:версі\w*|version|variant)\b|"
                          r"\b(?:версі\w*\s+з|version\s+with)\s+SPI\b", re.I)
_VOLTAGE = re.compile(r"(?<!\w)(\d+(?:[.,]\d+)?)\s*[вv]\b", re.I)
_SPEED = re.compile(r"(?<!\w)(\d+(?:[.,]\d+)?)\s*(?:кгц|khz)\b", re.I)
_RESISTANCE = re.compile(r"(?<!\w)(\d+(?:[.,]\d+)?)\s*(?:ком|kω|kohm)\b", re.I)
_CAPACITANCE = re.compile(r"(?<!\w)(\d+(?:[.,]\d+)?)\s*(?:пф|pf)\b", re.I)
_ROLE = {"controller": r"контролер(?:ом)?|керує|керувати|controller|master",
         "target": r"відповідач(?:ем)?|відповідає|target|slave",
         "adapter": r"перетворювач|двонапрямний буфер|level shifter"}


def spi_variant_query(question: str, model: str, titles: Iterable[str]) -> str | None:
    """Шукає явно назване джерело або контакти SPI-версії саме цієї моделі."""
    cited = {folded(match[0][1:-1]) for match in _QUOTED.finditer(question)}
    for title in titles:
        if folded(title) in cited and names(title, model) and _SPI_VARIANT.search(title):
            return title
    wording = folded(_QUOTED.sub(" ", question))
    component = re.compile(rf"(?<![\w-]){re.escape(folded(model))}(?![\w-])")
    for mention in component.finditer(wording):
        after = _CLAUSE.split(wording[mention.end():], maxsplit=1)[0]
        nearby = re.split(r"\b(?:і|й|та|and)\b", after, maxsplit=1)[0]
        if _SPI_VARIANT.search(nearby):
            return f"{model} SPI версія інтерфейс контакти CS SCK MOSI"
    return None


def _numbers(pattern: re.Pattern, text: str) -> set[float]:
    """Повертає числа з явно зазначеною одиницею."""
    return {float(number.replace(",", ".")) for number in pattern.findall(text)}


def _positive_value(pattern: re.Pattern, text: str) -> float | None:
    """Повертає одне явно вказане додатне значення."""
    values = _numbers(pattern, text)
    return next(iter(values)) if len(values) == 1 and min(values) > 0 else None


def _roles(left: str, right: str) -> set[str]:
    """Шукає роль поруч із назвою в тій самій частині речення."""
    preceding = _CLAUSE.split(left)[-1]
    following = _CLAUSE.split(right)[0]
    return {role for role, words in _ROLE.items()
            if re.search(rf"\b(?:{words})\b[^\d]{{0,48}}$", preceding, re.I)
            or re.search(rf"\b(?:{words})\b", following, re.I)}


def _looks_like_model(text: str) -> bool:
    """Відсіює назви шин і контактів, залишає номери деталей і багатослівні назви плат."""
    if re.fullmatch(r"(?:i2c\d*|spi\d*|uart\d*|gpio\d+|0x[0-9a-f]+)", text, re.I):
        return False
    words = text.split()
    return (bool(_MODEL.search(text)) or (len(words) > 1 and all(word.istitle() for word in words))
            or (len(words) > 1 and re.fullmatch(_NUMERIC_SUFFIX, words[-1]) is not None))


def _known_mentions(question: str, cards: dict, chunks) -> list[re.Match]:
    """Знаходить моделі з питання, підтверджені назвою або текстом дозволеного джерела."""
    candidates = [match for match in _MODEL_PHRASE.finditer(question) if _looks_like_model(match[0])]
    if not candidates:
        return []
    documents = [folded(card.title) for card in cards.values()]
    documents.extend(folded(chunk.text) for chunk in chunks if any(alias.source_id in cards for alias in chunk.aliases))
    known: dict[str, bool] = {}
    confirmed = []
    for match in candidates:
        suffix = _TRAILING_NUMBER.search(match[0])
        shorter = _MODEL_PHRASE.match(question, match.start(), match.start() + suffix.start()) if suffix else None
        for candidate in (match, shorter):
            if candidate is None or not _looks_like_model(candidate[0]):
                continue
            model = folded(candidate[0])
            if model not in known:
                pattern = re.compile(rf"(?<![\w-]){re.escape(model)}(?![\w-])")
                known[model] = any(pattern.search(text) for text in documents)
            if known[model]:
                confirmed.append(candidate)
                break
    return confirmed


def _named_roles(left: str, right: str) -> set[str]:
    """Прив’язує явну роль після імені або іменник ролі перед ним."""
    following = _CLAUSE.split(right)[0]
    after = {role for role, words in _ROLE.items() if re.search(rf"\b(?:{words})\b", following, re.I)}
    if after:
        return after
    preceding = re.split(r"\b(?:і|й|та|and)\b", _CLAUSE.split(left)[-1], flags=re.I)[-1]
    nominal = {**_ROLE, "controller": r"контролер(?:ом)?|controller|master"}
    return {role for role, words in nominal.items()
            if re.search(rf"\b(?:{words})\b[^\d]{{0,48}}$", preceding, re.I)}


def _named_devices(question: str, mentions: list[re.Match]) -> dict[str, Device] | None:
    """Визначає явні ролі та заповнює другу роль за єдиного іншого компонента."""
    by_role, unassigned = {}, {}
    for index, mention in enumerate(mentions):
        before = mentions[index - 1].end() if index else 0
        after = mentions[index + 1].start() if index + 1 < len(mentions) else len(question)
        left, right = question[before:mention.start()], question[mention.end():after]
        roles = _named_roles(left, right)
        if len(roles) > 1:
            return None
        local_supply = re.match(r"\s*(?:на|at)\s+(\d+(?:[.,]\d+)?)\s*[вv]\b", right, re.I)
        supply = _positive_value(_VOLTAGE, local_supply[0]) if local_supply else None
        device = Device(name=mention[0], supply_v=supply)
        if not roles:
            unassigned.setdefault(folded(device.name), device)
            continue
        role = next(iter(roles))
        previous = by_role.get(role)
        if previous and folded(previous.name) != folded(device.name):
            return None
        by_role[role] = device
    missing = {"controller", "target"} - by_role.keys()
    assigned = {folded(device.name) for device in by_role.values()}
    other = [device for name, device in unassigned.items() if name not in assigned]
    if len(missing) == 1 and len(other) == 1:
        by_role[next(iter(missing))] = other[0]
    if not {"controller", "target"} <= by_role.keys() or len({folded(d.name) for d in by_role.values()}) != len(by_role):
        return None
    return by_role


def explicit_devices(question: str, cards: dict, chunks) -> Request | None:
    """Відновлює однозначно названі пристрої, не підставляючи невідомі умови."""
    if not re.search(r"[iі]\s*[2²]\s*[cс]", question, re.I):
        return None
    text = _QUOTED.sub(lambda match: " " * len(match[0]), question)
    by_role = _named_devices(text, _known_mentions(text, cards, chunks))
    if not by_role:
        return None
    first, second = by_role["controller"], by_role["target"]
    common = re.search(r"\b(?:живлення обох|both (?:supplies|devices))\s+\d+(?:[.,]\d+)?\s*[вv]\b", text, re.I)
    if common:
        voltage = _positive_value(_VOLTAGE, common[0])
        if first.supply_v is None:
            first.supply_v = voltage
        if second.supply_v is None:
            second.supply_v = voltage
    pullup = re.search(r"(?:підтягуван\w*|підтягнути|pull.?up)\s+"
                       r"(?:(?:sda\s+(?:і|та|and)\s+scl|i[2²]c)\s+)?(?:до|to)\s+\d+(?:[.,]\d+)?\s*[вv]\b",
                       text, re.I)
    resistance = _positive_value(_RESISTANCE, text)
    bus = Bus(voltage_v=_positive_value(_VOLTAGE, pullup[0]) if pullup else None,
              pullup_ohm=resistance * 1000 if resistance is not None else None,
              capacitance_pf=_positive_value(_CAPACITANCE, text))
    adapter = by_role.get("adapter")
    return Request(interface="i2c", controller=first, target=second, adapter=adapter.name if adapter else None,
                   bus=bus, speed_khz=_positive_value(_SPEED, text))


def explicit_comparison(question: str, cards: dict, voltages: list[float]) -> Request | None:
    """Відновлює точний розбір лише за однозначних моделей, ролей, рівнів і частоти."""
    if len(voltages) < 2 or not re.search(r"\b[iі][2²][cс]\b", question, re.I):
        return None
    if re.search(r"\b(?:ревіз\w*|revision|rev\.)\b", question, re.I):
        return None
    catalog_models = {match.group().casefold() for card in cards.values() for match in _MODEL.finditer(card.title)}
    mentions = [match for match in _MODEL.finditer(question) if match.group().casefold() in catalog_models]
    by_role = {}
    for index, mention in enumerate(mentions):
        before = mentions[index - 1].end() if index else 0
        after = mentions[index + 1].start() if index + 1 < len(mentions) else len(question)
        left, right = question[before:mention.start()], question[mention.end():after]
        for role in _roles(left, right):
            if role in by_role:
                return None
            voltage = _numbers(_VOLTAGE, _BOUNDARY.split(right)[0])
            if role != "adapter" and (len(voltage) != 1 or min(voltage) <= 0):
                return None
            by_role[role] = Device(name=mention.group(), supply_v=next(iter(voltage)) if role != "adapter" else None)
    speeds = _numbers(_SPEED, question)
    if set(by_role) != _ROLE.keys() or len(speeds) != 1 or min(speeds) <= 0:
        return None
    if len({part.name.casefold() for part in by_role.values()}) != len(by_role):
        return None
    return Request(interface="i2c", controller=by_role["controller"], target=by_role["target"],
                   adapter=by_role["adapter"].name, speed_khz=next(iter(speeds)), direct_voltages_v=voltages)
