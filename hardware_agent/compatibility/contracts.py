"""Внутрішні контракти режиму сумісності й безпечне подання висновку."""

from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from hardware_agent.tools.contracts import Evidence
from hardware_rag.documents import StrictRecord

Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=90)]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Verdict = Literal["compatible_direct", "compatible_with_conditions", "incompatible", "insufficient_data"]
Parameter = Literal[
    "controller", "target", "sda", "scl", "open_drain", "address", "programmable_address", "seven_bit",
    "supply_min", "supply_max", "signal_max", "vih", "vil", "vol", "sink", "speed", "min_speed", "rise",
    "bidirectional", "i2c_translation", "adapter_low_min", "adapter_low_max", "adapter_high_min", "adapter_high_max",
]

VERDICT_LABELS = {
    "compatible_direct": "Сумісні напряму",
    "compatible_with_conditions": "Сумісні за умов",
    "incompatible": "Несумісні в заданому сценарії",
    "insufficient_data": "Недостатньо даних",
}


class Device(StrictRecord):
    """Модель, ревізія за потреби та задане живлення компонента."""

    name: Label
    revision: Label | None = None
    supply_v: Positive | None = None


class Bus(StrictRecord):
    """Верхня оцінка ємності та ефективне підтягування сегмента шини."""

    voltage_v: Positive | None = None
    pullup_ohm: Positive | None = None
    capacitance_pf: Positive | None = None


class Request(StrictRecord):
    """Сценарій користувача без довільно підставлених електричних параметрів."""

    interface: Literal["i2c", "other", "unknown"]
    controller: Device | None = None
    target: Device | None = None
    bus: Bus = Field(default_factory=Bus)
    direct_voltages_v: Annotated[list[Positive], Field(max_length=4)] = Field(default_factory=list)
    adapter_buses: Annotated[list[Bus], Field(max_length=2)] = Field(default_factory=list)
    adapter: Label | None = None
    adaptation: Literal["allowed", "direct_only", "unspecified"] = "unspecified"
    speed_khz: Positive | None = None
    speed_selectable: bool = False
    address: Annotated[int, Field(ge=0, le=127)] | None = None
    special_transaction: Label | None = None


class Fact(StrictRecord):
    """Одна характеристика з фрагментом і можливим доказом застосовності."""

    parameter: Parameter
    value: Annotated[float, Field(allow_inf_nan=False)] | str | bool
    unit: Literal["", "V", "mV", "Hz", "kHz", "MHz", "ns", "us", "mA", "uA", "VDD"] = ""
    chunk_id: str = Field(min_length=1, max_length=160)
    quote: str = Field(min_length=3, max_length=160)
    identity_chunk_id: str | None = Field(default=None, max_length=160)
    identity_quote: str | None = Field(default=None, max_length=160)
    at_supply_v: Positive | None = None
    at_vol_v: Positive | None = None


class Extraction(StrictRecord):
    """Витяг характеристик однієї моделі з виданих моделі уривків."""

    model: Label
    facts: list[Fact] = Field(max_length=18)


@dataclass(frozen=True)
class Check:
    """Підсумок перевірки або назва критичного параметра, якого бракує."""

    label: str
    outcome: Literal["pass", "blocked", "unknown"]
    detail: str
    chunk_ids: tuple[str, ...] = ()
    adapter_can_help: bool = False


@dataclass(frozen=True)
class Result:
    """Вердикт видається лише для штатно завершеного оцінювання."""

    status: Literal["completed", "clarify", "unsupported", "unavailable"]
    message: str
    verdict: Verdict | None = None
    checks: list[Check] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Забороняє службовому результату містити вердикт про сумісність."""
        if (self.status == "completed") != (self.verdict is not None):
            raise ValueError("Вердикт належить лише завершеній перевірці")


def render(result: Result, evidence: dict[str, Evidence], mask) -> list[str]:
    """Формує підсумок і виводить тільки прив’язані дозволені цитати."""
    lines = [VERDICT_LABELS[result.verdict]] if result.verdict else []
    lines.append(result.message)
    used: dict[str, int] = {}
    labels = {"pass": "підтверджено", "blocked": "перешкода", "unknown": "потрібні дані"}
    for check in result.checks:
        refs = [used.setdefault(key, len(used) + 1) for key in dict.fromkeys(check.chunk_ids)]
        suffix = " " + " ".join(f"[{number}]" for number in refs) if refs else ""
        lines.append(f"- {check.label} · {labels[check.outcome]} — {check.detail}{suffix}")
    for key, number in used.items():
        hit = evidence[key]
        pages = f", с. {hit.page_start}" if hit.page_start else ""
        if hit.page_end and hit.page_end != hit.page_start:
            pages += f"–{hit.page_end}"
        lines.append(f"[{number}] {hit.source.title}{pages} · {hit.source.url}")
    return [mask(line) for line in lines]
