"""Пояснює задокументовані можливості й прогалини в оцінці прямої шини I²C."""

import re
from math import isclose

from hardware_agent.tools.contracts import Evidence

from .contracts import Check, Request
from .level_shift import Datasheet

# Шукаємо підтримуваний режим окремо від електричних гарантій.
NUMBER = r"\d+(?:\.\d+)?"
STANDARD_MODE = rf"\bstandard mode\s*\(({NUMBER})\s*(?:kbit/s|kHz)\).{{0,550}}?\bI2C peripheral\b"
SLAVE_ADDRESS = r"\bI2C bus\b.{0,450}?\bslave addressing\s*\(\s*7[- ]bit only\s*\)"
SCL_TABLE = r"\bTable\s+\d+\.\s+SCL frequency\s*\("
TYPICAL_COLUMNS = r"\|\s*Min\s*\|\s*Typ\s*\|\s*Max\s*\|\s*Unit\b"
TYPICAL_SINK = (rf"(?m)^I\s*OL\s*\|\s*(?:\d+\s*)?Low-level sink current\s*"
                rf"\(VDD\s*=\s*({NUMBER})\s*V,\s*V(?:\s*OL)?\s*=\s*(?:OL\s*)?({NUMBER})\s*V,\s*"
                rf"PAD_DRIVER\s*=\s*(\d+)\)\s*\|\s*[—–-]\s*\|\s*({NUMBER})\s*\|\s*[—–-]\s*\|\s*mA\b")
OPEN_DRAIN = r"\bWhen configured as open-drain, the PMOS connected.{0,130}?is disabled, but is still present\b"


def documented_bus_checks(request: Request, profile, evidence: dict[str, Evidence]) -> list[Check]:
    """Збирає пояснення про режим, реальну адресу й гарантовані електричні межі."""
    speed, address = request.speed_khz, request.address
    if speed is None or address is None or not getattr(profile, "chunks", ()):
        return []

    selected: dict[str, Evidence] = {}
    controller = Datasheet(request.controller, profile, selected)
    target = Datasheet(request.target, profile, selected)
    standard = controller.find(STANDARD_MODE)
    addressing = target.find(SLAVE_ADDRESS)
    timing = target.find(rf"(?m)^\s*{re.escape(f'{speed:g}')}\s*\|\s*0x[0-9a-f]+\b", heading=SCL_TABLE)
    typical = controller.find(TYPICAL_SINK, heading=TYPICAL_COLUMNS)
    if standard is None or addressing is None or timing is None or typical is None:
        return []
    if not isclose(float(standard.groups[0]), speed):
        return []

    vdd, vol, driver, current = typical.groups
    checks = [
        Check("Документований режим I²C", "pass",
              f"{request.controller.name} підтримує стандартний режим {speed:g} кГц. "
              f"Таблиця {request.target.name} наводить {speed:g} кГц за своїх умов налаштування.",
              (standard.evidence.chunk_id, timing.evidence.chunk_id)),
        Check(f"{request.target.name} · 7-бітна адресація", "pass",
              "Документовано 7-бітну адресацію в ролі відповідача.", (addressing.evidence.chunk_id,)),
        Check(f"{request.target.name} · фактична адреса", "unknown",
              f"0x{address:02X} задано в запиті. Налаштуйте власну адресу відповідача у прошивці "
              "та звірте її, якщо оцінюєте готову збірку.", (addressing.evidence.chunk_id,)),
        Check(f"{request.controller.name} · типовий струм стоку", "pass",
              f"У колонці Typ наведено IOL {current} мА за VDD {vdd} В, VOL {vol} В та PAD_DRIVER={driver}.",
              (typical.evidence.chunk_id,)),
        Check("Електричні умови прямої шини", "unknown",
              "Для вибраних GPIO SDA/SCL потрібні гарантовані пороги HIGH і LOW, рівень VOL і струм IOL "
              "у заданому режимі, а також допустимий час наростання за цієї ємності й підтягування. "
              "Типове значення IOL не встановлює гарантовану межу.", (typical.evidence.chunk_id,)),
    ]
    if mode := target.find(OPEN_DRAIN, heading=r"\bI2C characteristics\b"):
        checks.insert(-1, Check(f"{request.target.name} · режим виводів", "pass",
                                "За конфігурації open-drain PMOS вимикається і фізично залишається у виводі. "
                                "Цей опис задає умови перевірки конкретних GPIO.", (mode.evidence.chunk_id,)))
    evidence.update(selected)
    return checks
