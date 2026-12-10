"""Порівняння підтверджених параметрів I²C і присвоєння вердикту."""

from dataclasses import dataclass, field
from math import isclose

from .contracts import Bus, Check, Device, Parameter, Request, Result, Verdict
from .evidence import VerifiedFact

RULE_VERSION = "i2c-2"
# UM10204 §7.1 задає час наростання від 30 % до 70 % напруги підтягування.
RISE_FACTOR = 0.8473
OHM_PF_TO_NS = 1e-3
AMP_TO_MA = 1000
FIRST_ADDRESS = 0x08
LAST_ADDRESS = 0x77


@dataclass(frozen=True)
class Part:
    """Компонент із підтвердженими та суперечливими характеристиками."""

    name: str
    facts: dict[Parameter, VerifiedFact] = field(default_factory=dict)
    conflicts: dict[Parameter, tuple[str, ...]] = field(default_factory=dict)

    def check(self, parameter: Parameter, label: str, predicate, expected: str = "", *,
              adapter_can_help: bool = False) -> Check:
        """Перевіряє один факт і додає пов’язані докази або причину невизначеності."""
        label = f"{self.name} · {label}"
        item = self.facts.get(parameter)
        if item is None:
            ids = self.conflicts.get(parameter, ())
            message = "застосовні джерела суперечать одне одному" if ids else "потрібне підтверджене значення"
            return Check(label, "unknown", message, ids)
        value = ("підтримується" if item.value else "підтримку виключено") if isinstance(item.value, bool) else item.value
        detail = f"{value}{' · ' + expected if expected else ''}"
        if predicate(item.value):
            return Check(label, "pass", detail, item.chunk_ids)
        return Check(label, "blocked", detail, item.chunk_ids, adapter_can_help)


def _conditions(request: Request) -> str:
    """Форматує зафіксовані користувачем умови й політику адаптації."""
    names = [f"{device.name} {device.revision or ''}".strip() for device in (request.controller, request.target)]
    speed = f" · {request.speed_khz:g} кГц" if request.speed_khz is not None else ""
    policy = {"direct_only": "тільки пряме підключення", "allowed": "узгодження рівнів дозволено",
              "unspecified": "допустимість адаптації не задано"}
    return f"{' ↔ '.join(names)} · I²C{speed} · {policy[request.adaptation]}."


def _choose_speed(controller: Part, target: Part) -> float | None:
    """Обирає спільну задокументовану швидкість або межу перетину діапазонів."""
    parts = (controller, target)
    maxima = [part.facts.get("speed") for part in parts]
    if any(item is None for item in maxima) or any("min_speed" in part.conflicts for part in parts):
        return None
    candidate = min(item.value for item in maxima)
    for part, maximum in zip(parts, maxima):
        minimum = part.facts.get("min_speed")
        if (minimum is None and maximum.value != candidate) or (minimum is not None and minimum.value > candidate):
            return None
    return candidate


def _device_checks(part: Part, device: Device, role: Parameter, request: Request) -> list[Check]:
    """Перевіряє режим I²C, виводи, живлення та задану швидкість пристрою."""
    checks = [part.check(role, "роль на шині", lambda item: item is True),
              part.check("sda", "вивід SDA", lambda item: bool(item)),
              part.check("scl", "вивід SCL", lambda item: bool(item)),
              part.check("open_drain", "відкритий стік", lambda item: item is True)]
    if device.supply_v is None:
        checks.append(Check(f"{part.name} · живлення", "unknown", "потрібна робоча напруга живлення"))
    else:
        supply = device.supply_v
        checks.extend([part.check("supply_min", "мінімум живлення, В", lambda value: value <= supply,
                                  f"задане живлення {supply:g} В"),
                       part.check("supply_max", "максимум живлення, В", lambda value: value >= supply,
                                  f"задане живлення {supply:g} В")])
    speed = request.speed_khz
    if speed is None:
        checks.append(Check(f"{part.name} · швидкість", "unknown", "потрібна задана спільна швидкість"))
    else:
        checks.append(part.check("speed", "максимальна швидкість, кГц", lambda value: value >= speed,
                                 f"потрібно {speed:g} кГц"))
        if "min_speed" in part.facts or "min_speed" in part.conflicts:
            checks.append(part.check("min_speed", "мінімальна швидкість, кГц", lambda value: value <= speed,
                                     f"потрібно {speed:g} кГц"))
    return checks


def _address(controller: Part, target: Part, requested: int | None) -> list[Check]:
    """Перевіряє формат адресації та документовану адресу відповідача."""
    checks = [controller.check("seven_bit", "7-бітна адресація", lambda item: item is True)]
    fixed = target.facts.get("address")
    programmable = target.facts.get("programmable_address")
    if programmable and programmable.value is True and requested is not None:
        checks.append(Check(f"{target.name} · адреса", "pass" if FIRST_ADDRESS <= requested <= LAST_ADDRESS else "blocked",
                            f"задано 0x{requested:02X} для програмованої 7-бітної адреси", programmable.chunk_ids))
    elif fixed is not None:
        value = str(fixed.value)
        try:
            address = int(value, 16 if value.lower().startswith("0x") else 10)
        except ValueError:
            checks.append(Check(f"{target.name} · адреса", "unknown", "потрібна адреса у 7-бітному форматі", fixed.chunk_ids))
        else:
            valid = FIRST_ADDRESS <= address <= LAST_ADDRESS and requested in (None, address)
            detail = f"задокументовано 0x{address:02X}" + (f" · запитано 0x{requested:02X}" if requested is not None else "")
            checks.append(Check(f"{target.name} · 7-бітна адреса", "pass" if valid else "blocked", detail, fixed.chunk_ids))
    else:
        ids = target.conflicts.get("address", ())
        checks.append(Check(f"{target.name} · адреса", "unknown", "потрібна фіксована або вибрана програмована адреса", ids))
    return checks


def _bus_checks(first: Part, second: Part, bus: Bus, *, translated: bool = False) -> list[Check]:
    """Оцінює рівні, гарантований струм стоку та фронт на одному сегменті."""
    voltage, resistance, capacitance = bus.voltage_v, bus.pullup_ohm, bus.capacitance_pf
    checks = []
    prefix = f"{first.name} ↔ {second.name}"
    if voltage is None or resistance is None or capacitance is None:
        missing = [label for value, label in ((voltage, "напруга підтягування"), (resistance, "опір підтягування"),
                                              (capacitance, "максимальна ємність сегмента")) if value is None]
        checks.append(Check(prefix, "unknown", "потрібно уточнити " + ", ".join(missing)))
    if voltage is not None:
        # Напруга сегмента перетворювача перевіряється за діапазоном відповідного боку.
        for part in (first,) if translated else (first, second):
            checks.append(part.check("signal_max", "верхня робоча межа сигналу, В", lambda value: value >= voltage,
                                     f"підтягування {voltage:g} В", adapter_can_help=True))
        for part in (first, second):
            checks.append(part.check("vih", "поріг HIGH, В", lambda value: value <= voltage,
                                     f"підтягування {voltage:g} В", adapter_can_help=True))
    for driver, receiver in ((first, second), (second, first)):
        low = driver.facts.get("vol")
        if low is None:
            checks.append(driver.check("vol", "гарантований рівень LOW", bool))
        else:
            checks.append(receiver.check("vil", "поріг LOW, В", lambda value: low.value <= value,
                                         f"{driver.name} видає до {low.value:g} В", adapter_can_help=True))
            previous = checks[-1]
            checks[-1] = Check(previous.label, previous.outcome, previous.detail,
                               (*low.chunk_ids, *previous.chunk_ids), previous.adapter_can_help)
            if voltage is not None and resistance is not None:
                checks.append(_sink(driver, low, voltage, resistance))
    if resistance is not None and capacitance is not None:
        rise = RISE_FACTOR * resistance * capacitance * OHM_PF_TO_NS
        checks.extend(part.check("rise", "граничний час наростання, нс", lambda value: value >= rise,
                                 f"оцінка {rise:.1f} нс для {resistance:g} Ом і {capacitance:g} пФ")
                      for part in (first, second))
    return checks


def _sink(driver: Part, low: VerifiedFact, voltage: float, resistance: float) -> Check:
    """Звіряє струм підтягування з умовою, за якої гарантовано VOL."""
    sink = driver.facts.get("sink")
    if sink is not None and (sink.at_vol_v is None or not isclose(sink.at_vol_v, low.value)):
        return Check(f"{driver.name} · струм стоку", "unknown", "потрібне значення струму за того самого VOL",
                     (*low.chunk_ids, *sink.chunk_ids))
    required = max(0, voltage - low.value) / resistance * AMP_TO_MA
    result = driver.check("sink", "гарантований струм стоку, мА", lambda value: value >= required,
                          f"потрібно {required:.3g} мА за VOL {low.value:g} В")
    return Check(result.label, result.outcome, result.detail, (*low.chunk_ids, *result.chunk_ids))


def _translated(request: Request, parts: tuple[Part, Part], adapter: Part) -> list[Check]:
    """Перевіряє перетворення для двох сегментів із заданими параметрами."""
    checks = [adapter.check("bidirectional", "двонапрямність", lambda value: value is True),
              adapter.check("i2c_translation", "перетворення рівнів I²C", lambda value: value is True)]
    if request.speed_khz is not None:
        checks.append(adapter.check("speed", "максимальна швидкість, кГц", lambda value: value >= request.speed_khz,
                                    f"потрібно {request.speed_khz:g} кГц"))
    if len(request.adapter_buses) != 2 or any(bus.voltage_v is None for bus in request.adapter_buses):
        return [*checks, Check(adapter.name, "unknown", "потрібні напруги й параметри підтягування обох сегментів")]
    segments = sorted(zip(parts, request.adapter_buses), key=lambda pair: pair[1].voltage_v)
    for (part, bus), side in zip(segments, ("low", "high")):
        voltage = bus.voltage_v
        checks.extend([adapter.check(f"adapter_{side}_min", "мінімум напруги боку, В", lambda value: value <= voltage,
                                     f"сегмент {part.name} · {voltage:g} В"),
                       adapter.check(f"adapter_{side}_max", "максимум напруги боку, В", lambda value: value >= voltage,
                                     f"сегмент {part.name} · {voltage:g} В")])
        checks.extend(_bus_checks(part, adapter, bus, translated=True))
    return checks


def evaluate(request: Request, controller: Part, target: Part, adapter: Part | None = None) -> Result:
    """Присвоює один вердикт з урахуванням доказів і меж допустимих змін."""
    if request.speed_khz is None and request.speed_selectable:
        request = request.model_copy(update={"speed_khz": _choose_speed(controller, target)})
    base = [*_device_checks(controller, request.controller, "controller", request),
            *_device_checks(target, request.target, "target", request), *_address(controller, target, request.address)]
    if request.special_transaction:
        base.append(Check("Команди й транзакції", "unknown", "потрібне підтвердження конкретної транзакції"))
    direct = _bus_checks(controller, target, request.bus)
    verdict: Verdict = "insufficient_data"
    detail = "Наведено підтверджені перевірки та відсутні умови."
    checks = [*base, *direct]
    if any(check.outcome == "blocked" for check in base):
        verdict, detail = "incompatible", "Обов’язкова умова інтерфейсу або заданої конфігурації суперечить документації."
    elif all(check.outcome == "pass" for check in checks):
        verdict, detail = "compatible_direct", "З’єднайте SDA із SDA, SCL із SCL, узгодьте землю і застосуйте перевірене підтягування."
    elif any(check.outcome == "blocked" for check in direct):
        if request.adaptation == "direct_only":
            verdict, detail = "incompatible", "Пряме з’єднання блокує задокументована розбіжність. Адаптацію виключено умовами."
        elif adapter and request.adaptation == "allowed":
            translated = _translated(request, (controller, target), adapter)
            checks.extend(translated)
            if all(check.outcome == "pass" for check in [*base, *translated]):
                verdict = "compatible_with_conditions"
                detail = f"Використайте {adapter.name} між двома перевіреними сегментами SDA/SCL з окремими підтягуваннями."
        else:
            checks.append(Check("Адаптація", "unknown", "потрібен дозвіл на адаптацію й докази для придатного перетворювача"))
    return Result("completed", f"{_conditions(request)} {detail}", verdict, checks)
