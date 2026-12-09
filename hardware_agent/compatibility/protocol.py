"""Зіставляє явні вимоги I²C з адресацією та вибором інтерфейсу в даташиті."""

import re

from hardware_agent.tools.contracts import Evidence

from .contracts import Check, Request, Result
from .evidence import folded
from .level_shift import Datasheet

# Обмежені формулювання відокремлюють повний набір адрес від прикладу однієї адреси.
ADDRESS_LIST = (r"\b(?:the\s+)?only\s+(?:supported\s+)?(?:7[- ]bit\s+)?(?:device\s+)?addresses\s+are\s+"
                r"((?:0x[0-7][0-9a-f]\s*(?:,\s*(?:and\s+)?|or\s+|and\s+))*0x[0-7][0-9a-f])\s*(?:[.;]|$)")
ADDRESS_BITS = (r"\b7[- ]bit\s+(?:(?:device|slave|target)\s+)?address\s+is\s+([01x]{7})\b[^.!?]*[.]"
                r"\s*(?:the\s+)?([1-7])\s+(?:MSB|most significant)\s+bits\s+are\s+fixed\b")
DUAL_REQUIRED = re.compile(
    r"(?=.*\b(?:вимага\w*|потріб\w*|require\w*|must|need\w*)\b)"
    r"(?=.*\b(?:два|дві|двох|two|dual|подвійн\w*)\b)(?=.*\b10\s*[-– ]\s*(?:біт\w*|bit)\b)"
    r"(?=.*\b(?:одночасно|одночасн\w*|одночас|simultaneous\w*|at the same time|подвійн\w*|dual)\b)"
    r"(?=.*\b(?:адрес\w*|addresses|addressing)\b)"
)
DUAL_MODE = r"\b(7|10)[- ]bit\s+dual\s+(?:slave\s+|target\s+)?addressing\b"
GENERAL_TEN = r"\b(?:7\s*(?:/|[- ]bit\s+and\s+))?10[- ]bit\s+addressing(?:\s+mode)?\b"

# Застосовуємо вибір рівнем лише коли документ задає обидва режими одного контакту.
SELECT_I2C = (r"\bif\s+([A-Z][A-Z0-9_]{1,9})\s+is\s+(?:connected|tied|pulled)\s+to\s+"
              r"(V[A-Z0-9_]+|HIGH|LOW|GND)\s*,\s+(?:the\s+)?I2C\s+(?:interface|mode)\s+is\s+(?:active|enabled|selected)\b")
BOOT_LEVEL = r"\b(?:already\s+outputs?|(?:held|driven|sampled)\s+at)\s+(?:the\s+)?{rail}(?:\s+level)?\s+during\s+power[- ]on[- ]reset\b"
PIN_ADDRESS = (r"\b(?:connecting|tying|setting)\s+([A-Z][A-Z0-9_]{{1,9}})\s+to\s+{rail}\s+"
               r"(?:results in|selects|sets)\s+(?:the\s+)?(?:(?:slave|device|target)\s+)?address\s+"
               r"(?:[01]{{7}}\s*\(\s*)?(0x[0-7][0-9a-f])\b")
PIN_CONNECTION = (r"\b{pin}\s+(?:[а-яіїєґa-z’'-]+\s+){{0,3}}(?:до|на|to|at)\s+{rail}\b"
                  r"|\b{pin}\s*(?:→|=|—)\s*{rail}\b")
CHANGE_ALLOWED = re.compile(r"\b(?:дозволено|можна|may|allow\w*)\b[^.!?]{0,100}\b(?:змін\w*|перепая\w*|change|rewire)\b")
POWER_CYCLE = re.compile(r"\b(?:перезапуст\w*|перезапуск\w*)\s+живлення\b|\bpower[ -]cycl\w*\b")
CHECKED_BUS = re.compile(r"\b(?:перевірен\w*|verified|validated)\b")


def documented_protocol(request: Request, question: str, profile, evidence: dict[str, Evidence]) -> Result | None:
    """Застосовує лише документовані перевірки протоколу до сформульованих вимог."""
    if not getattr(profile, "chunks", ()):
        return None
    wording = folded(question)
    if not (DUAL_REQUIRED.match(wording) or (request.address is not None and request.adaptation == "direct_only")
            or (CHANGE_ALLOWED.search(wording) and POWER_CYCLE.search(wording))):
        return None
    selected: dict[str, Evidence] = {}
    target = Datasheet(request.target, profile, selected)
    result = (_dual_addressing(request, wording, target, profile, selected)
              or _fixed_address(request, target)
              or _interface_selection(request, wording, target))
    if result is not None:
        evidence.update({cid: selected[cid] for check in result.checks for cid in check.chunk_ids})
    return result


def _dual_addressing(request: Request, wording: str, target: Datasheet, profile, selected: dict[str, Evidence]) -> Result | None:
    """Відділяє розрядність подвійного режиму від підтримки звичайної 10-бітної адреси."""
    if not DUAL_REQUIRED.match(wording):
        return None
    dual = target.find(DUAL_MODE)
    if dual is None or dual.groups[0] != "7" or target.find(r"\b10[- ]bit\s+dual\b"):
        return None
    checks = [Check(f"{request.target.name} · подвійна адресація відповідача", "blocked",
                    "Документований апаратний подвійний режим має 7-бітні адреси. "
                    "Загальна підтримка 10-бітної адресації не дає двох 10-бітних власних адрес.",
                    (dual.evidence.chunk_id,))]
    controller = Datasheet(request.controller, profile, selected)
    if ordinary := controller.find(GENERAL_TEN):
        checks.insert(0, Check(f"{request.controller.name} · формат адреси", "pass",
                               "Контролер підтримує звичайну 10-бітну адресацію.",
                               (ordinary.evidence.chunk_id,)))
    return Result("completed", "Вимога двох одночасних 10-бітних адрес в одному відповідачі не виконується.",
                  "incompatible", checks)


def _fixed_address(request: Request, target: Datasheet) -> Result | None:
    """Перевіряє запитану адресу тільки за повним документованим набором."""
    if request.address is None or request.adaptation != "direct_only":
        return None
    proof = target.find(ADDRESS_LIST)
    if proof is not None:
        values = {int(value, 16) for value in re.findall(r"0x[0-7][0-9a-f]", proof.groups[0], re.IGNORECASE)}
    elif proof := target.find(ADDRESS_BITS):
        bits, count = proof.groups
        width = int(count)
        prefix, suffix = bits[:width], bits[width:]
        if "x" in prefix.casefold() or suffix.casefold() != "x" * len(suffix) or len(suffix) > 3:
            return None
        values = {(int(prefix, 2) << len(suffix)) + offset for offset in range(1 << len(suffix))}
    else:
        return None
    if request.address in values:
        return None
    choices = ", ".join(f"0x{value:02X}" for value in sorted(values))
    straps = _address_straps(proof.evidence.text, values)
    check = Check(f"{request.target.name} · доступні адреси", "blocked",
                  f"Документований набір 7-бітних адрес: {choices}. {straps}Запитано 0x{request.address:02X}.",
                  (proof.evidence.chunk_id,))
    return Result("completed", "Прямий обмін за вказаною адресою неможливий.", "incompatible", [check])


def _address_straps(text: str, values: set[int]) -> str:
    """Пояснює перемичку, коли той самий доказ зіставляє кожний рівень із повним набором адрес."""
    options = re.findall(PIN_ADDRESS.format(rail=r"(GND|LOW|HIGH|V[A-Z0-9_]+)"), text, re.IGNORECASE)
    if (len(options) == len(values) and {int(value, 16) for _, _, value in options} == values
            and len({pin.upper() for pin, _, _ in options}) == 1):
        wiring = ", ".join(f"{pin.upper()} → {rail.upper()} дає 0x{int(value, 16):02X}" for pin, rail, value in options)
        return f"{wiring}. "
    selector = re.search(r"\b(?:least significant|last|lowest) bit\s+(?:is\s+)?"
                         r"(?:(?:changed|changeable|selected|controlled) by|depends on)\s+([a-z][a-z0-9_]{1,9})\b",
                         folded(text))
    return f"Молодший біт адреси визначає рівень {selector[1].upper()}. " if selector else ""


def _interface_selection(request: Request, wording: str, target: Datasheet) -> Result | None:
    """Підтверджує зміну режиму за явної проводки й документованого запуску."""
    if not (CHANGE_ALLOWED.search(wording) and POWER_CYCLE.search(wording)):
        return None
    on = target.find(SELECT_I2C)
    if on is None:
        return None
    pin, rail = on.groups
    if rail.upper() in {"LOW", "GND"}:
        return None
    off = target.find(rf"\bif\s+{pin}\s+is\s+(?:pulled down|(?:connected|tied|pulled)\s+to\s+(?:LOW|GND))"
                      r"\s*,\s+(?:the\s+)?(SPI|UART)\s+(?:interface|mode)\s+is\s+(?:active|activated|selected|enabled)\b")
    if off is None or off.evidence.doc_id != on.evidence.doc_id or not _wired_to(wording, pin, r"(?:gnd|low)"):
        return None
    boot = target.find(BOOT_LEVEL.format(rail=rail))
    if boot is None or boot.evidence.doc_id != on.evidence.doc_id:
        return None
    checks = [Check(f"{request.target.name} · вибір інтерфейсу", "blocked",
                    f"Низький рівень {pin} активує {off.groups[0]}. Під’єднайте {pin} до {rail} "
                    "й перезапустіть живлення, щоб рівень був заданий під час запуску.",
                    tuple(dict.fromkeys(hit.evidence.chunk_id for hit in (on, off, boot))))]
    for rail_pattern in (r"(GND|LOW)", r"(V[A-Z0-9_]+|HIGH)"):
        address = target.find(PIN_ADDRESS.format(rail=rail_pattern))
        if address is not None and address.evidence.doc_id == on.evidence.doc_id:
            addr_pin, addr_rail, value = address.groups
            if _wired_to(wording, addr_pin, addr_rail.casefold()) and (request.address in (None, int(value, 16))):
                checks.append(Check(f"{request.target.name} · адреса", "pass",
                                    f"{addr_pin} → {addr_rail} задає 0x{int(value, 16):02X}.",
                                    (address.evidence.chunk_id,)))
                break
    if len(checks) == 2 and _confirmed_wiring(wording, request.speed_khz):
        return Result("completed", "Зв’язок через I²C можливий після зміни вибору інтерфейсу.",
                      "compatible_with_conditions", checks)
    checks.append(Check("Умови прямої шини", "unknown",
                        "Звірте адресу, рівні, швидкість і підтягування для готової схеми."))
    return Result("completed", "Для I²C треба змінити вибір інтерфейсу й підтвердити умови прямої шини.",
                  "insufficient_data", checks)


def _wired_to(wording: str, pin: str, rail: str) -> bool:
    """Зіставляє заявлене підключення контакту з потрібною опорною точкою."""
    pattern = PIN_CONNECTION.format(pin=re.escape(pin.casefold()), rail=rail)
    return any(not re.search(r"\b(?:не|not|never|no)\b", match[0]) for match in re.finditer(pattern, wording))


def _confirmed_wiring(wording: str, speed: float | None) -> bool:
    """Визнає раніше перевірену шину, якщо всі три характеристики підтверджені в одному реченні."""
    for sentence in re.split(r"[.!?;]", wording):
        if re.search(r"\b(?:не|not|unverified)\b", sentence):
            continue
        if (speed and CHECKED_BUS.search(sentence) and re.search(r"рівн\w*|levels?\b", sentence)
                and re.search(r"підтягуван\w*|pull[ -]?ups?\b", sentence)
                and re.search(r"частот\w*|clock|speed", sentence)):
            return True
    return False
