"""Відокремлює спостереження з опублікованої збірки від її електричних гарантій."""

import re
from dataclasses import dataclass
from textwrap import shorten

from hardware_agent.tools.contracts import Evidence

from .contracts import Check, Request, Result
from .evidence import folded, names
from .examples import REPRODUCE, _article_id

# Для текстового прикладу вимагаємо комплектуючі й спостереження про роботу збірки.
PARTS = re.compile(r"комплектуюч|список компонент|комплектующ|понадобят|знадобля|"
                   r"bill of materials|parts list|you will need|required components")
OBSERVED = re.compile(r"\b(?:при тестуванні|під час випробуван\w*|при испытани\w*|during (?:the )?test|"
                      r"testing showed|отримав\w* можливість|получил\w* возможность|was able to|worked as expected)\b",
                      re.IGNORECASE)
NEGATIVE = re.compile(r"\b(?:не|not|failed|непрацездатн\w*|incorrect\w*|unable|without success)\b")
DIRECT = re.compile(r"\b(?:прям\w* підключен\w*|direct (?:link|wiring|connection)|без (?:окремого )?моста|"
                    r"no (?:separate )?bridge)\b")
ALTERNATIVE = re.compile(r"\b(?:інш\w* ревізі\w*|невідом\w* ревізі\w*|different revision|unknown revision|"
                         r"змін\w* (?:провод\w*|живлен\w*|частот\w*)|"
                         r"change (?:the )?(?:wiring|supply|frequency))\b")
BRIDGE = re.compile(r"\b(?:level shifter|i2c bridge|перетворювач рівнів|мост i2c|міст i2c)\b")
CONTROLLER_I2C = re.compile(r"(?:\bi2c\s+(?:bus )?(?:interfaces?|controllers?|master)\b|"
                            r"\b(?:інтерфейс\w*|контролер\w*)\s+i2c\b|\bi2c\s+інтерфейс\w*)")
# У переліку деталей архітектура МК допомагає прив’язати плату до явно згаданого контролера схеми.
CONTROLLER_ROW = re.compile(r"^(?:контролер|керуюча плата|(?:main |host )?controller|host board)\s*[:—–-]\s*(.+)$",
                            re.IGNORECASE)
CONTROLLER_WIRING = re.compile(r"\b(?:схем\w*|під[’']?єднан\w*|підключен\w*|подключени\w*|wiring|connect\w*)\b"
                               r"[^.!?]{0,100}\b(?:до|к|to)\s+(?:the\s+)?(?:контролер\w*|controller)\b")
MCU_ROW = re.compile(r"\b(?:avr|arm(?: cortex[- ]\w+)?|risc[- ]v|mcu)\s+[a-z]+[a-z0-9-]*\d\w*\b")
EXCERPT_LIMIT = 210


@dataclass(frozen=True)
class ArticleEvidence:
    """Згадка відповідача та дозволені уривки конкретної статті."""

    target: Evidence
    passages: tuple[Evidence, ...]

    @classmethod
    def find(cls, request: Request, question: str, profile) -> "ArticleEvidence | None":
        """Знаходить однозначно названу статтю зі згадкою відповідача поруч з I²C."""
        source_id = _article_id(question, profile.cards)
        if source_id is None:
            return None
        passages = tuple(
            Evidence(chunk_id=chunk.chunk_id, doc_id=chunk.document_id, text=profile.mask(chunk.text),
                     source=profile.cards[source_id],
                     page_start=getattr(chunk, "page_start", None) if chunk.aliases[0].source_id == source_id else None,
                     page_end=getattr(chunk, "page_end", None) if chunk.aliases[0].source_id == source_id else None)
            for chunk in getattr(profile, "chunks", ()) if any(alias.source_id == source_id for alias in chunk.aliases)
        )
        target = next((hit for hit in passages if _mentions_i2c_target(hit.text, request.target.name)), None)
        return cls(target, passages) if target is not None else None

    def reproduced(self, request: Request, question: str, evidence: dict[str, Evidence]) -> Result | None:
        """Підтверджує роботу тієї самої збірки за складом і спостереженням автора."""
        wording = folded(question)
        if not _unchanged_reproduction(request, wording):
            return None
        parts = folded(self.target.text)
        if not (PARTS.search(parts) and names(parts, request.controller.name) and not BRIDGE.search(parts)):
            return None
        observation = _reported_operation(self.passages, self.target.doc_id)
        if observation is None:
            return None
        operation_hit, excerpt = observation
        evidence.update({hit.chunk_id: hit for hit in (self.target, operation_hit)})
        row = _target_row(self.target.text, request.target.name)
        parts_detail = f"Стаття включає {request.controller.name} та {request.target.name} з інтерфейсом I²C до цієї збірки."
        if row:
            parts_detail += f" Запис про модуль у переліку: «{row}»."
        checks = [
            Check("Комплектуючі", "pass", parts_detail, (self.target.chunk_id,)),
            Check("Робота збірки", "pass", f"Спостереження автора: «{excerpt}»", (operation_hit.chunk_id,)),
            Check("Межі підтвердження", "unknown",
                  "Точні контакти SDA/SCL, адресу, живлення й підтягування потрібно звірити за схемою збірки. "
                  "Вердикт стосується відтворення заявленого прямого з’єднання у збірці зі статті.",
                  (self.target.chunk_id,)),
        ]
        return Result("completed", "Роботу пари підтверджено для відтворення опублікованої збірки.",
                      "compatible_direct", checks)

    def gaps(self, request: Request, controller_hits: dict[str, Evidence], evidence: dict[str, Evidence]) -> list[Check]:
        """Пояснює застосовність згадки про модуль до іншої проводки або ревізії."""
        evidence[self.target.chunk_id] = self.target
        article_controller = _example_controller(self.target.text)
        article_detail = "Названа стаття описує цей модуль у конфігурації з I²C."
        if article_controller:
            article_detail += f" Контролер тієї збірки наведено як «{article_controller}»."
        checks = [Check(f"{request.target.name} · приклад I²C", "pass", article_detail, (self.target.chunk_id,))]
        support = next((hit for hit in controller_hits.values()
                        if (names(hit.source.title, request.controller.name) or names(hit.text, request.controller.name))
                        and CONTROLLER_I2C.search(folded(hit.text))
                        and (not request.controller.revision or names(hit.source.title, request.controller.revision))), None)
        if support is not None:
            checks.append(Check(f"{request.controller.name} · інтерфейс", "pass",
                                "Джерело підтверджує інтерфейс I²C контролера.", (support.chunk_id,)))
        checks.append(Check(f"{request.target.name} · умови цієї плати", "unknown",
                            "Потрібні мікросхема або ревізія модуля, допустиме живлення VCC, пороги SDA/SCL "
                            "і схема підтягування до напруги обраної шини. Описаний приклад цього не встановлює.",
                            (self.target.chunk_id,)))
        return checks


def _reported_operation(passages: tuple[Evidence, ...], doc_id: str) -> tuple[Evidence, str] | None:
    """Зберігає короткий уривок про результат роботи й відповідне джерело."""
    for hit in passages:
        if hit.doc_id != doc_id:
            continue
        for paragraph in re.split(r"\n\s*\n", hit.text):
            if NEGATIVE.search(folded(paragraph)):
                continue
            for sentence in re.split(r"(?<=[.!?])\s+", " ".join(paragraph.split())):
                if mark := OBSERVED.search(sentence):
                    return hit, shorten(sentence[mark.start():], width=EXCERPT_LIMIT, placeholder="…")
    return None


def _component_rows(text: str) -> list[str]:
    """Повертає рядки після заголовка переліку до початку опису проводки."""
    rows = []
    active = False
    for line in text.splitlines():
        row = line.strip()
        if not row:
            continue
        if not active:
            active = row.endswith(":") and bool(PARTS.search(folded(row)))
        elif CONTROLLER_WIRING.search(folded(row)):
            break
        elif len(row) <= EXCERPT_LIMIT:
            rows.append(row)
    return rows


def _target_row(text: str, model: str) -> str | None:
    """Показує рядок про модуль лише за однозначної згадки моделі та інтерфейсу."""
    matches = {row for row in _component_rows(text) if names(row, model) and names(row, "I2C")}
    return next(iter(matches)) if len(matches) == 1 else None


def _example_controller(text: str) -> str | None:
    """Знаходить контролер у переліку за прямою роллю або однозначною платою МК зі схеми."""
    rows = _component_rows(text)
    explicit = {match[1] for row in rows if (match := CONTROLLER_ROW.fullmatch(row))}
    boards = {row for row in rows if MCU_ROW.search(folded(row)) and not names(row, "I2C")}
    if len(explicit) == 1:
        return next(iter(explicit))
    if not explicit and len(boards) == 1 and CONTROLLER_WIRING.search(folded(text)):
        return next(iter(boards))
    return None


def _mentions_i2c_target(text: str, model: str) -> bool:
    """Зіставляє компонент та інтерфейс у межах абзацу з перевіркою заперечень у реченні про шину."""
    return any(names(paragraph, model) and any(names(sentence, "I2C") and not NEGATIVE.search(folded(sentence))
               for sentence in re.split(r"[.!?;](?!\d)", paragraph)) for paragraph in re.split(r"\n\s*\n", text))


def _unchanged_reproduction(request: Request, wording: str) -> bool:
    """Відсіює змінену конфігурацію, для якої сам факт роботи збірки недостатній."""
    direct = request.adaptation == "direct_only" or DIRECT.search(wording)
    return bool(REPRODUCE.search(wording) and direct and not ALTERNATIVE.search(wording)
                and not (request.adapter or request.adapter_buses or request.direct_voltages_v or request.speed_selectable)
                and request.address is None and request.speed_khz is None and not request.special_transaction
                and all(value is None for value in request.bus.model_dump().values())
                and all(device.revision is None and device.supply_v is None for device in (request.controller, request.target)))
