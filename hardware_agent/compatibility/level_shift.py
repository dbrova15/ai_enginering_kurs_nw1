"""Точний пошук I²C-таблиць і перевірка варіантів підтягування."""

import re
import unicodedata
from dataclasses import dataclass

from hardware_agent.tools.contracts import Evidence
from hardware_agent.tools.dispatch import ToolContext

from .contracts import Check, Device, Request, Result
from .evidence import folded, names

DECIMAL = r"\d+(?:\.\d+)?"
ABSOLUTE = r"absolute maximum ratings"
ABSOLUTE_PIN = rf"voltage at any interface pin[^\n]*?v\s*dd(?:io)?\s*\+\s*({DECIMAL})(?:\s*\|\s*)+v\b"
HIGH = rf"v\s*ih\s*\|\s*high.level input voltage\s*\|[^|\n]*?({DECIMAL})\s*[×*]\s*v\s*dd\b"
SUPPLY_RANGE = rf"supply voltage, ([ab])-side bus[^\n]*?\|\s*(?:\|\s*)*({DECIMAL})(?:\(\d+\))?\s+({DECIMAL})\s*\|"
LOW_CONTENTION = (r"v\s*ilc\s*input voltage contention[^\n]*?\bsdab\b"
                  rf"[^\n]*?\|\s*({DECIMAL})\s*\|\s*(?:\|\s*)*v\b")
LOW_PROSE = rf"on the b-side must be below\s*(?:ilc\s*ol\s*)?({DECIMAL})\s*v\b"
BUS_STANDARD = rf"standard mode\s*\(({DECIMAL})\s*(?:kbit/s|khz)\)"
ADDRESS_STRAP = rf"(connecting|connect) (\w+) to (\w+)[^.;]*?\((0x[0-9a-f]{{2}})\)"
INTERFACE_STRAP = r"(\w+) must be connected to (\w+) to select\s+(?:the\s+)?i2c interface"
SIGNAL_MAPPING = r"(\w+)\s*:\s*(?:serial\s+)?(?:clock|data)\s*\((scl|sda)\)"


@dataclass(frozen=True)
class Match:
    """Значення з рядка дозволеного документа й прив’язані цитати."""

    groups: tuple[str, ...]
    evidence: Evidence


class Datasheet:
    """Цільовий пошук по дозволених чанках, прив’язаних до точної моделі."""

    def __init__(self, device: Device, profile, evidence: dict[str, Evidence], *, subject: str | None = None):
        """Обирає документацію точного варіанта або сторінки з явним твердженням про його можливості."""
        self.device, self.evidence = device, evidence
        source_ids = _source_ids(device, profile.cards)
        self.entries = []
        self.ids = set()
        self.subjects = {}
        if subject and not source_ids and device.revision is None:
            for chunk in profile.chunks:
                source_id = chunk.aliases[0].source_id
                if (source_id in profile.cards and getattr(chunk, "page_start", None) is not None
                        and re.search(subject, folded(chunk.text))):
                    key = (chunk.document_id, source_id, chunk.page_start)
                    self.subjects.setdefault(key, chunk)
        for chunk in profile.chunks:
            for alias in chunk.aliases:
                key = (chunk.document_id, alias.source_id, getattr(chunk, "page_start", None))
                if alias.source_id in source_ids or (key in self.subjects and alias == chunk.aliases[0]):
                    self.entries.append((chunk, profile.cards[alias.source_id], alias == chunk.aliases[0]))
                    break

    def find(self, pattern: str, *, heading: str | None = None) -> Match | None:
        """Знаходить однозначний збіг; опційно звіряє заголовок тієї ж сторінки."""
        results = {}
        for chunk, card, canonical in self.entries:
            match = re.search(pattern, unicodedata.normalize("NFKC", chunk.text), re.IGNORECASE | re.DOTALL)
            if match is None or (heading and not self._has_heading(chunk, heading)):
                continue
            groups = tuple(match.groups())
            hit = Evidence(chunk_id=chunk.chunk_id, doc_id=chunk.document_id, text=chunk.text,
                           source=card, page_start=chunk.page_start if canonical else None,
                           page_end=chunk.page_end if canonical else None)
            results.setdefault(tuple(folded(value) for value in groups), Match(groups, hit))
        if len(results) != 1:
            return None
        found = next(iter(results.values()))
        self.ids.add(found.evidence.chunk_id)
        self.evidence[found.evidence.chunk_id] = found.evidence
        return found

    def subject_reference(self, hit: Evidence) -> str | None:
        """Додає цитату з тієї самої сторінки, якщо застосовність встановлено за її текстом."""
        chunk = self.subjects.get((hit.doc_id, hit.source.source_id, hit.page_start))
        if chunk is None:
            return None
        self.evidence[chunk.chunk_id] = Evidence(
            chunk_id=chunk.chunk_id, doc_id=chunk.document_id, text=chunk.text, source=hit.source,
            page_start=chunk.page_start, page_end=chunk.page_end,
        )
        return chunk.chunk_id

    def _has_heading(self, chunk, heading: str) -> bool:
        """Звіряє тип таблиці за заголовком у тому самому документі й на тій самій сторінці."""
        return chunk.page_start is not None and any(
            other.document_id == chunk.document_id and other.page_start == chunk.page_start
            and re.search(heading, other.text, re.IGNORECASE) for other, _, _ in self.entries
        )


def _source_ids(device: Device, cards: dict) -> set[str]:
    """Зіставляє точний номер деталі навіть за наявності префікса виробника."""
    codes = re.findall(r"\b(?=[a-z0-9-]*[a-z])(?=[a-z0-9-]*\d)[a-z0-9]+(?:-[a-z0-9]+)*\b", folded(device.name))
    return {sid for sid, card in cards.items()
            if (names(card.title, device.name) or (codes and all(names(card.title, code) for code in codes)))
            and (not device.revision or names(card.title, device.revision))}


def _direct_options(voltages: list[float], books: tuple[Datasheet, Datasheet]) -> list[Check]:
    """Порівнює вказані напруги з документованими верхньою межею та VIH."""
    bounds = [(book, book.find(ABSOLUTE_PIN, heading=ABSOLUTE), book.find(HIGH)) for book in books]
    checks = []
    for voltage in voltages:
        blockers = []
        for book, maximum, high in bounds:
            supply = book.device.supply_v
            if supply is None:
                continue
            if maximum and voltage > supply + float(maximum.groups[0]):
                limit = supply + float(maximum.groups[0])
                blockers.append(Check(f"Напряму · {voltage:g} В", "blocked",
                                      f"перевищує абсолютну межу входів {book.device.name} ({limit:g} В)",
                                      (maximum.evidence.chunk_id,)))
            if high and voltage < supply * float(high.groups[0]):
                limit = supply * float(high.groups[0])
                blockers.append(Check(f"Напряму · {voltage:g} В", "blocked",
                                      f"нижче гарантованого порога HIGH {book.device.name} ({limit:g} В)",
                                      (high.evidence.chunk_id,)))
        checks.extend(blockers or [Check(f"Напряму · {voltage:g} В", "unknown",
                                         "потрібна повна перевірка робочих меж обох компонентів")])
    return checks


def _adapter_rails(books: tuple[Datasheet, Datasheet], adapter: Datasheet) -> Check:
    """Зіставляє сторони й живлення з рекомендованими діапазонами перетворювача."""
    if any(book.device.supply_v is None for book in books):
        return Check(adapter.device.name, "unknown", "потрібні напруги обох сегментів")
    low, high = sorted(books, key=lambda book: book.device.supply_v)
    ranges = [adapter.find(SUPPLY_RANGE.replace("([ab])", f"({side})"),
                           heading=r"recommended operating conditions") for side in ("a", "b")]
    if not all(ranges):
        return Check(adapter.device.name, "unknown", "потрібні документовані діапазони живлення A/B")
    details = (f"{low.device.name} → бік A, VCCA {low.device.supply_v:g} В; "
               f"{high.device.name} → бік B, VCCB {high.device.supply_v:g} В; спільна GND")
    compatible = all(float(hit.groups[1]) <= book.device.supply_v <= float(hit.groups[2])
                     for book, hit in zip((low, high), ranges))
    return Check(f"{adapter.device.name} · сторони", "pass" if compatible else "blocked", details,
                 tuple(hit.evidence.chunk_id for hit in ranges))


def _adapter_checks(request: Request, books: tuple[Datasheet, Datasheet], adapter: Datasheet) -> list[Check]:
    """Формує документовані умови монтажу, увімкнення та режиму I²C."""
    controller, target = books
    speed = controller.find(BUS_STANDARD)
    target_mode = target.find(r"i2c slave interface[^\n]*|standard, fast, high speed")
    adapter_mode = adapter.find(r"supports standard mode as well as fast mode i2c")
    if speed and target_mode and adapter_mode and request.speed_khz and request.speed_khz <= float(speed.groups[0]):
        bus_mode = Check("Частота", "pass", f"I²C Standard-mode, {request.speed_khz:g} кГц",
                         (speed.evidence.chunk_id, target_mode.evidence.chunk_id, adapter_mode.evidence.chunk_id))
    else:
        bus_mode = Check("Частота", "unknown", "потрібне підтвердження спільного режиму I²C для трьох пристроїв")
    drive = adapter.find(r"bidirectional buffer with level.shifting capabilities")
    enable = adapter.find(r"active.high enable \(en\) input with an internal pull.up to v\s*(?:,\s*which[^\n]*\s*)?ccb")
    pullups = adapter.find(r"each side of the repeater must have a pull.?up resistor")
    contention_table = adapter.find(LOW_CONTENTION)
    contention = adapter.find(LOW_PROSE)
    checks = [_adapter_rails(books, adapter), bus_mode]
    if (drive and enable and pullups and contention and contention_table
            and float(contention.groups[0]) == float(contention_table.groups[0])):
        limit = float(contention.groups[0])
        checks.append(Check("Підключення й умови", "pass",
                            f"застосуйте двонапрямний буфер для SDA і SCL, тримайте EN у HIGH відносно VCCB; "
                            "підтягніть SDA і SCL окремо до напруги кожного сегмента; "
                            f"підберіть опори за ємністю, часом наростання та струмом стоку. "
                            f"У режимі конкуренції за шину LOW від пристрою на боці B має бути нижче {limit:g} В",
                            tuple(hit.evidence.chunk_id for hit in (drive, enable, pullups, contention_table, contention))))
    else:
        checks.append(Check("Підключення й умови", "unknown", "потрібні документовані EN, підтягування та межа LOW боку B"))
    if request.address is not None:
        checks.append(_target_address(request, target))
    return checks


def _target_address(request: Request, target: Datasheet) -> Check:
    """Відтворює документовану конфігурацію I²C й адреси відповідача."""
    address = f"0x{request.address:02x}"
    strap = target.find(ADDRESS_STRAP.replace(r"0x[0-9a-f]{2}", address))
    interface = target.find(INTERFACE_STRAP)
    sda = target.find(SIGNAL_MAPPING.replace("scl|sda", "sda"))
    scl = target.find(SIGNAL_MAPPING.replace("scl|sda", "scl"))
    if not (strap and interface and sda and scl):
        return Check("Режим відповідача", "unknown", f"потрібно підтвердити I²C і спосіб вибору адреси {address}")
    detail = (f"{interface.groups[0]} → {interface.groups[1]} для I²C; {strap.groups[1]} → {strap.groups[2]} "
              f"для 7-бітної адреси {address}; {sda.groups[0]} → SDA, {scl.groups[0]} → SCL")
    return Check("Режим відповідача", "pass", detail, tuple(hit.evidence.chunk_id for hit in (strap, interface, sda, scl)))


def compare_pullups(request: Request, profile, ctx: ToolContext, evidence: dict[str, Evidence]) -> Result:
    """Зіставляє всі альтернативи й повертає умовну схему лише за повного набору доказів."""
    ctx.meter.step()
    books = (Datasheet(request.controller, profile, evidence), Datasheet(request.target, profile, evidence))
    direct = _direct_options(request.direct_voltages_v, books)
    checks = direct.copy()
    all_blocked = all(check.outcome == "blocked" for check in direct)
    verdict = "incompatible" if all_blocked and request.adaptation == "direct_only" else "insufficient_data"
    message = "Перевірено кожну запропоновану напругу прямого підтягування за доступними доказами."
    search_books = list(zip(("controller", "target"), books))
    if request.adapter and request.adaptation == "allowed":
        ctx.meter.step()
        adapter = Datasheet(Device(name=request.adapter), profile, evidence)
        search_books.append(("adapter", adapter))
        shifted = _adapter_checks(request, books, adapter)
        checks.extend(shifted)
        if all_blocked and not request.special_transaction and all(check.outcome == "pass" for check in shifted):
            verdict = "compatible_with_conditions"
            message = f"Обидва сегменти можуть працювати через {request.adapter} за наведених умов."
    for side, book in search_books:
        ctx.trace.emit("compatibility_focused_search", side=side, chunk_ids=sorted(book.ids))
    return Result("completed", message, verdict, checks)
