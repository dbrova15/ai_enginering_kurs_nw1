"""Відтворює документовану збірку I²C за таблицею підключення та кодом."""

import re
from dataclasses import dataclass
from math import isclose

from hardware_agent.tools.contracts import Evidence

from .contracts import Check, Request, Result
from .evidence import folded, names

# Шукаємо названу конфігурацію й окремо звіряємо її умови.
TITLE = re.compile(r'«([^»]+)»|“([^”]+)”|"([^"]+)"')
REPRODUCE = re.compile(r"(?<!не )\b(?:відтворю\w*|у конфігурації з|тим самим|той самий)\b")
SUPPLY = re.compile(r"\bживлення\s+(?:модуля\s+|дисплея\s+)?(\d+(?:[.,]\d+)?)\s*[вv]\b")
VOLTAGE = re.compile(r"(\d+(?:[.,]\d+)?)\s*[vв]\b")
PINS = frozenset({"sda", "scl", "vcc", "gnd"})
MAPPING = re.compile(r"\bконтакт(?:ом)?(?:\s+[a-z][\w-]*){0,3}\s+([a-z]*\d+)\s*"
                     r"(?:під['’]?(?:єднано|ключено)|[—–-])\s*до\s+(sda|scl)\b")
REWIRE = re.compile(r"(?<!не )\bможна\s+(?:поміняти|переставити)\b")
BARE_MODULE = re.compile(r"\bбез\s+(?:i2c[- ]+)?адаптер\w*\b")
BUS_INSTANCE = re.compile(r"\bi2c\s*(\d+)\b")
CONTROLLER_HEADER = re.compile(r"пін модуля\s*[-–—]\s*пін\s+(.+)", re.IGNORECASE)
VCC_REQUEST = re.compile(r"(\d+(?:[.,]\d+)?)\s*[вv]\s+на\s+vcc\b")
PIN_CODE = re.compile(r"^\s*(sda|scl)\s*=\s*machine\.pin\(\s*(\d+)\s*\)\s*$", re.MULTILINE)
CLOCK_CODE = re.compile(r"^\s*freq\s*=\s*(\d+)\s*$", re.MULTILINE)
BUS_CODE = re.compile(r"\bmachine\.i2c\(\s*(\d+)\s*,\s*sda\s*=\s*sda\s*,"
                      r"\s*scl\s*=\s*scl\s*,\s*freq\s*=\s*freq\s*\)")


@dataclass(frozen=True)
class Wiring:
    """Документовані контакти пристроїв і напруга живлення модуля."""

    pins: dict[str, str]
    volts: float
    adapter: bool = False


@dataclass(frozen=True)
class BusCode:
    """Контролер шини, призначення GPIO та частота з коду тієї самої статті."""

    index: str
    gpio: dict[str, str]
    khz: float


def _article_id(question: str, cards: dict) -> str | None:
    """Звіряє цитовану назву з каталогом, у тому числі без підзаголовка після двокрапки."""
    titles = {folded(next(part for part in match.groups() if part is not None))
              for match in TITLE.finditer(question)}
    matches = []
    for source_id, card in cards.items():
        title = folded(card.title.replace(r"\(", "(").replace(r"\)", ")"))
        if titles.intersection({title, title.partition(":")[0]}):
            matches.append(source_id)
    return matches[0] if len(matches) == 1 else None


def _pipe_wiring(text: str, controller: str, target: str) -> Wiring | None:
    """Читає двоколонкову таблицю з назвами обох компонентів у заголовку."""
    lines = [folded(line) for line in text.splitlines() if "|" in line]
    for index, line in enumerate(lines):
        left, _, right = line.partition("|")
        if not (names(left, controller) and names(right, target)):
            continue
        rows = {right.strip(): left.strip() for left, _, right in
                (row.partition("|") for row in lines[index + 1:index + 5])}
        if rows.keys() != PINS:
            continue
        pins = {signal: re.match(r"\d+\b", value) for signal, value in rows.items()}
        volts = VOLTAGE.search(rows["vcc"])
        if volts and all(pins.values()) and all(names(rows[key], key) for key in ("sda", "scl", "gnd")):
            return Wiring({key: match[0] for key, match in pins.items()}, _volts(volts[1]))
    return None


def _inline_wiring(text: str, controller: str, target: str) -> Wiring | None:
    """Читає рядки модуля, якщо та сама стаття явно називає встановлений I²C-адаптер."""
    summary = folded(text)
    if not names(summary, controller) or not re.search(
            rf"(?<![\w-]){re.escape(folded(target))}\s+з\s+i2c\s+адаптер\w*", summary):
        return None
    prefix = re.escape(folded(target).split()[0])
    line_pattern = re.compile(rf"{prefix}:\s*(sda|scl|gnd|vcc)\s+[-–—]\s+(\S+)")
    rows = dict(match.groups() for line in text.splitlines() if (match := line_pattern.fullmatch(folded(line))))
    if rows.keys() != PINS or rows["gnd"] != "gnd":
        return None
    volts = VOLTAGE.fullmatch(rows["vcc"])
    if not volts or not all(re.fullmatch(r"[a-z]*\d+", rows[key]) for key in ("sda", "scl")):
        return None
    return Wiring({**rows, "vcc": ""}, _volts(volts[1]), adapter=True)


def _bus_code(text: str) -> BusCode | None:
    """Зіставляє GPIO й частоту з викликом конструктора MicroPython у тому самому уривку."""
    assignments = PIN_CODE.findall(text.casefold())
    gpio = dict(assignments)
    clock = CLOCK_CODE.search(text)
    bus = BUS_CODE.search(text.casefold())
    if len(assignments) == 2 and gpio.keys() == {"sda", "scl"} and clock and bus:
        return BusCode(bus[1], gpio, int(clock[1]) / 1000)
    return None


def _volts(value: str) -> float:
    """Перетворює десятковий запис напруги з таблиці або запиту."""
    return float(value.replace(",", "."))


def check_documented_example(request: Request, question: str, profile, evidence: dict[str, Evidence]) -> Result | None:
    """Перевіряє лише явно відтворювану збірку або її описану перестановку дротів."""
    wording = folded(question)
    article = _article_id(question, profile.cards)
    if article is None or not REPRODUCE.search(wording) or request.adapter or request.adapter_buses or request.direct_voltages_v:
        return None
    if any(value is not None for value in request.bus.model_dump().values()):
        return None
    if request.address is not None or request.speed_selectable or request.special_transaction:
        return None
    chunks = [chunk for chunk in getattr(profile, "chunks", ()) if any(a.source_id == article for a in chunk.aliases)]
    controller, target = request.controller, request.target
    if controller.revision or target.revision:
        return None
    parsed = next(((chunk, wiring) for chunk in chunks if names(chunk.text, "I2C")
                   if (wiring := (_pipe_wiring(chunk.text, controller.name, target.name)
                                  or _inline_wiring(chunk.text, controller.name, target.name)))), None)
    if parsed is None:
        return None
    table, wiring = parsed
    if wiring.adapter and BARE_MODULE.search(wording):
        return None
    code = next(((chunk, config) for chunk in chunks if chunk.document_id == table.document_id
                 if (config := _bus_code(chunk.text))), None)
    supplies = [_volts(value) for value in SUPPLY.findall(wording)]
    if target.supply_v is not None:
        supplies.append(target.supply_v)
    if any(not isclose(value, wiring.volts) for value in supplies):
        return None
    if request.speed_khz is not None and (code is None or not isclose(code[1].khz, request.speed_khz)):
        return None
    if any(code is None or code[1].index != index for index in BUS_INSTANCE.findall(wording)):
        return None

    mappings = MAPPING.findall(wording)
    crossed = set(mappings) == {(wiring.pins["sda"], "scl"), (wiring.pins["scl"], "sda")} and len(mappings) == 2
    if (mappings or re.search(r"\b(?:зараз|наразі)\b", wording)) and not (crossed and code and REWIRE.search(wording)):
        return None
    return _example_result(profile, evidence, article, table, wiring, code, crossed)


def adapter_supply_checks(request: Request, question: str, profile, evidence: dict[str, Evidence]) -> list[Check]:
    """Зберігає проводку прикладу як доказ його напруги й пояснює потребу в даних про інший режим."""
    article = _article_id(question, profile.cards)
    wording = folded(question)
    stated = {_volts(value) for value in VCC_REQUEST.findall(wording)}
    if article is None or len(stated) != 1 or BARE_MODULE.search(wording):
        return []
    voltage = next(iter(stated))
    if request.target.supply_v is not None and not isclose(request.target.supply_v, voltage):
        return []
    for chunk in getattr(profile, "chunks", ()):
        if not any(alias.source_id == article for alias in chunk.aliases):
            continue
        header = next((match for line in chunk.text.splitlines()
                       if (match := CONTROLLER_HEADER.fullmatch(" ".join(line.split())))), None)
        if header is None:
            continue
        wiring = _inline_wiring(chunk.text, header[1], request.target.name)
        if wiring is None or isclose(voltage, wiring.volts):
            continue
        evidence[chunk.chunk_id] = Evidence(chunk_id=chunk.chunk_id, doc_id=chunk.document_id,
                                           text=profile.mask(chunk.text), source=profile.cards[article])
        return [
            Check("Живлення у прикладі", "pass",
                  f"У статті {request.target.name} з установленим I²C-адаптером підключено до {header[1]}. "
                  f"VCC живиться від {wiring.volts:g} В.", (chunk.chunk_id,)),
            Check(f"{request.target.name} · режим {voltage:g} В", "unknown",
                  f"Для підключення до {request.controller.name} потрібна точна мікросхема або ревізія адаптера. "
                  f"Звірте робочий діапазон живлення та логічні пороги SDA/SCL цієї плати при {voltage:g} В.",
                  (chunk.chunk_id,)),
        ]
    return []


def _example_result(profile, evidence: dict[str, Evidence], article: str, table, wiring: Wiring,
                    code: tuple | None, crossed: bool) -> Result:
    """Видає обмежений конфігурацією вердикт і цитує таблицю та застосований код."""
    chunks = [table] + ([code[0]] if code else [])
    for chunk in chunks:
        evidence[chunk.chunk_id] = Evidence(chunk_id=chunk.chunk_id, doc_id=chunk.document_id,
                                           text=profile.mask(chunk.text), source=profile.cards[article])
    pin_map = f"{wiring.pins['sda'].upper()} → SDA, {wiring.pins['scl'].upper()} → SCL"
    if code:
        config = code[1]
        pin_map = (f"фізичний контакт {wiring.pins['sda']} (GP{config.gpio['sda']}) → SDA, "
                   f"контакт {wiring.pins['scl']} (GP{config.gpio['scl']}) → SCL")
    supply = f"{wiring.volts:g} В"
    if wiring.pins["vcc"]:
        supply = f"Контакт {wiring.pins['vcc']} ({supply})"
    checks = [Check("Підключення за статтею", "pass",
                    f"{pin_map}. {supply} → VCC, {wiring.pins['gnd'].upper()} → GND. Земля спільна.",
                    tuple(c.chunk_id for c in chunks))]
    if wiring.adapter:
        checks.append(Check("Комплектація", "pass", "У статті використано модуль з установленим I²C-адаптером.",
                            (table.chunk_id,)))
    if code:
        checks.append(Check("Код прикладу", "pass", f"I²C{code[1].index}, {code[1].khz:g} кГц.", (code[0].chunk_id,)))
    if crossed:
        checks.insert(0, Check("Поточна проводка", "blocked",
                               "За незмінного коду SDA і SCL переплутані. Переставте два сигнальні дроти за схемою нижче.",
                               tuple(c.chunk_id for c in chunks)))
        return Result("completed", "Збірка зі статті може працювати після перестановки SDA і SCL.",
                      "compatible_with_conditions", checks)
    return Result("completed", "Пряме підключення описано для цієї збірки та налаштувань зі статті.",
                  "compatible_direct", checks)
