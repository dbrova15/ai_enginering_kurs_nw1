"""Керує читанням і витягом доказів у межах локального профілю ДЗ3."""

import re
from dataclasses import asdict, replace
from datetime import date
from itertools import zip_longest
from pathlib import Path

from pydantic import ValidationError

from hardware_agent.limits import ContractFailure, Limits, Meter, Stopped
from hardware_agent.model import Call, call_model, input_bound
from hardware_agent.session import Session
from hardware_agent.tools.contracts import Evidence, SearchArgs
from hardware_agent.tools.dispatch import ToolContext, Toolbox
from hardware_agent.trace import Trace
from hardware_rag.artifacts import canonical_json, text_digest

from .article_evidence import ArticleEvidence
from .contracts import Device, Extraction, Request, Result
from .evidence import folded, names, stated_number, verified
from .examples import adapter_supply_checks, check_documented_example
from .frequency import check_fixed_clock
from .interfaces import check_fixed_spi
from .level_shift import compare_pullups
from .partial_evidence import documented_bus_checks
from .protocol import documented_protocol
from .request_fields import explicit_comparison, explicit_devices, spi_variant_query
from .rules import RULE_VERSION, Part, evaluate

MODE = "compatibility"
PROMPT = Path("prompts/hw3/compatibility-v4/system.txt")
# Витяг усіх вирішальних параметрів потребує більше місця, ніж коротка відповідь ДЗ3.
COMPATIBILITY_LIMITS = replace(Limits(), output_tokens=2400, context_tokens=20000, steps=14)
# Три застосовні уривки дають місце для протокольного та електричного доказів.
FACT_HIT_LIMIT = 3
PRIMARY = "I2C SDA SCL controller target 7 bit address maximum clock timing"
ELECTRICAL = "I2C operating supply voltage VIH VIL VOL IOL sink current rise time pull-up"
ADAPTER = "bidirectional I2C level translation low side high side frequency VIL VIH VOL IOL rise time"
DIRECT_ONLY = re.compile(r"(?:лише|тільки) (?:напряму|пряме)|без (?:адаптації|перетворювача|адаптера|моста)|"
                         r"між (?:ними|пристроями|компонентами) (?:буде )?пряме (?:підключення|з'єднання)|"
                         r"\b(?:окремого )?(?:моста|перетворювача)\b[^.!?]{0,55}\bнемає\b|"
                         r"(?:міст|перетворювач) (?:заборонено|не планую)|direct.only|no (?:adapter|bridge)")
ALLOW_ADAPTER = re.compile(
    r"(?:дозвол\w*|можна).{0,24}(?:адаптаці|перетворювач|узгодження)|"
    r"(?:адаптаці\w*|перетворювач\w*|узгодження) дозволен|(?:allow|with) (?:a |an )?(?:level shifter|adapter)"
)
SELECT_SPEED = re.compile(r"(?:підбер\w*|обер\w*|вибер\w*).{0,24}(?:частот|швидкіст)|(?:choose|select).{0,24}(?:speed|frequency)")
PULLUP_OPTIONS = re.compile(r"(?:підтягуван\w*|pull.?ups?).{0,25}?(\d+(?:[.,]\d+)?)\s*[вv]\b"
                            r"\s*(?:або|чи|or)\s*(?:до\s+|to\s+)?(\d+(?:[.,]\d+)?)\s*[вv]\b")
HEX_ADDRESS = re.compile(r"(?:адрес\w*|address)\s+(0x[0-9a-f]{2})(?!\w)")


class Assessment:
    """Виконує ізольовану перевірку за дозволеними уривками без інструментів запису."""

    def __init__(self, model, worker, profile, prompt_path: Path, versions: dict):
        """Готує локальний адаптер, інструмент читання та версії оцінювання."""
        self.model, self.profile = model, profile
        self.toolbox = Toolbox(worker, None, None, None, None, allowed_tools=frozenset({"search_corpus"}),
                               filter_evidence=self._allowed_hit)
        self.prompt = prompt_path.read_text(encoding="utf-8")
        self.versions = {**versions, "mode": MODE, "rules": RULE_VERSION, "model": model.name,
                         "request_parser": "source-verified-4",
                         "fact_context": "device-focused-3", "fact_output": "short-citations-1",
                         "search_queries": "explicit-variant-1",
                         "interface_rules": "fixed-spi-1", "frequency_rules": "documented-clock-4",
                         "example_rules": "named-wiring-and-prose-5",
                         "protocol_rules": "address-and-mode-2",
                         "partial_evidence": "documented-gaps-1",
                         "prompt": {"version": prompt_path.parent.name, "sha256": text_digest(self.prompt)}}

    async def ask(self, question: str, limits: Limits = COMPATIBILITY_LIMITS) -> tuple[Result, dict[str, Evidence], dict]:
        """Перевіряє два компоненти й повертає висновок, докази та безпечний trace."""
        as_of = date.today()
        trace = Trace({**self.versions, "limits": asdict(limits), "as_of": as_of.isoformat()})
        meter = Meter(limits)
        ctx = ToolContext(meter, trace, Session(), as_of)
        evidence: dict[str, Evidence] = {}
        reason = "complete"
        trace.emit("start", question_sha256=text_digest(question))
        try:
            request = await self._structured(Request, {"stage": "request", "question": question}, ctx)
            request = _verified_request(request, question, self.profile.cards, ctx.trace,
                                        chunks=getattr(self.profile, "chunks", ()))
            stop = _check_request(request, question)
            result = stop if stop is not None else await self._evaluate(request, question, ctx, evidence)
        except (ContractFailure, Stopped) as error:
            reason = str(error)
            result = Result("unavailable", f"Перевірку перервано. Код {reason}.")
        trace.emit("stop", reason=reason, status=result.status, verdict=result.verdict,
                   cited=list(dict.fromkeys(key for check in result.checks for key in check.chunk_ids)),
                   steps=meter.steps, model_attempts=meter.model_attempts, usage_unknown=meter.usage_unknown,
                   reported_tokens=meter.reported_tokens)
        return result, evidence, trace.record()

    def _messages(self, data: dict) -> list[dict]:
        """Формує повідомлення, розмір яких перевіряється перед викликом моделі."""
        request_prompt, separator, fact_prompt = self.prompt.partition("\n--- facts ---\n")
        system = fact_prompt if separator and data["stage"] == "facts" else request_prompt
        return [{"role": "system", "content": system}, {"role": "user", "content": canonical_json(data)}]

    async def _structured(self, schema, data: dict, ctx: ToolContext):
        """Декодує типізований JSON від моделі та зберігає причину відмови."""
        stage = data["stage"]
        ctx.trace.emit("compatibility_stage", stage=stage)
        decision = await call_model(self.model, self._messages(data), [], ctx.meter, ctx.trace,
                                    response_schema=_response_format(schema))
        if decision.error or decision.call or not decision.content:
            raise ContractFailure(decision.error or "compatibility_model_decision")
        content = decision.content.strip()
        if content.startswith("```json") and content.endswith("```"):
            content = content[7:-3].strip()
        try:
            return schema.model_validate_json(content)
        except ValidationError as error:
            types = sorted({issue["type"] for issue in error.errors(include_input=False, include_context=False)})
            ctx.trace.emit("answer_error", code="compatibility_invalid_json", stage=stage, validation_types=types)
            raise ContractFailure("compatibility_invalid_json") from None

    async def _search(self, query: str, side: str, ctx: ToolContext, evidence: dict[str, Evidence]) -> dict[str, Evidence]:
        """Виконує окремий дозволений пошук, залишаючи в trace хеш та ID."""
        args = SearchArgs(query=query)
        ctx.trace.emit("compatibility_search", side=side, query_sha256=text_digest(args.query))
        output = await self.toolbox.execute(Call("compatibility", "search_corpus", args.model_dump_json()), ctx)
        if output.payload["status"] != "ok":
            raise ContractFailure(output.payload.get("code", "compatibility_retrieval_unavailable"))
        hits = {hit.chunk_id: hit for hit in output.evidence}
        evidence.update(hits)
        ctx.trace.emit("compatibility_evidence", side=side, chunk_ids=list(hits))
        return hits

    def _allowed_hit(self, hit: Evidence, trace: Trace) -> Evidence | None:
        """Звіряє дозвіл до передачі уривка моделі або запису його ID у trace."""
        if self.profile.cards.get(hit.source.source_id) == hit.source:
            return hit
        trace.emit("compatibility_rejected", codes=["source_not_in_profile"])
        return None

    async def _part(self, side: str, device: Device | None, hits: dict[str, Evidence], ctx: ToolContext) -> Part | None:
        """Приймає факти лише про запитану чи підтверджену модель перетворювача."""
        if not hits:
            return Part(device.name) if device else None
        data = {
            "stage": "facts", "side": side, "device": device.model_dump(exclude_none=True) if device else None,
            "hits": [],
        }
        included = self._fit_hits(data, hits, ctx)
        if not included:
            return Part(device.name) if device else None
        extracted = await self._structured(Extraction, data, ctx)
        if device and folded(device.name) != folded(extracted.model):
            ctx.trace.emit("compatibility_rejected", side=side, codes=["wrong_component"])
            return Part(device.name)
        facts, conflicts, rejected = verified(extracted, device.revision if device else None,
                                              device.supply_v if device else None, included, adapter=side == "adapter")
        if rejected:
            ctx.trace.emit("compatibility_rejected", side=side, codes=sorted(rejected))
        return Part(extracted.model, facts, conflicts) if device or facts else None

    def _fit_hits(self, data: dict, hits: dict[str, Evidence], ctx: ToolContext) -> dict[str, Evidence]:
        """Передає до трьох уривків з опорою на названу модель та перевіряє їхній розмір."""
        limits = ctx.meter.limits
        available = limits.context_tokens - limits.output_tokens
        response_format = _response_format(Extraction)
        model = data["device"]["name"] if data["device"] else None
        matched = {(hit.doc_id, hit.source.source_id) for hit in hits.values()
                   if model and (names(hit.source.title, model) or names(hit.text, model))}
        included = {}
        for hit in hits.values():
            if model and (hit.doc_id, hit.source.source_id) not in matched:
                continue
            data["hits"].append({"chunk_id": hit.chunk_id, "text": hit.text,
                                 "source_id": hit.source.source_id, "title": hit.source.title})
            if input_bound(self._messages(data), [], response_format) <= available:
                included[hit.chunk_id] = hit
                if len(included) == FACT_HIT_LIMIT:
                    break
            else:
                data["hits"].pop()
        ctx.trace.emit("compatibility_fact_context", side=data["side"], included=list(included),
                       omitted=len(hits) - len(included))
        if not included and (not model or matched):
            raise Stopped("context_limit")
        return included

    async def _evaluate(self, request: Request, question: str, ctx: ToolContext, evidence: dict[str, Evidence]) -> Result:
        """Шукає для обох ролей, за потреби доповнює видачу й перевіряє адаптацію."""
        if len(request.direct_voltages_v) > 1:
            return compare_pullups(request, self.profile, ctx, evidence)
        devices = {"controller": request.controller, "target": request.target}
        variant = spi_variant_query(question, request.target.name, (card.title for card in self.profile.cards.values()))
        hits = {}
        for side, device in devices.items():
            query = variant if side == "target" and variant else f"{device.name} {device.revision or ''} {PRIMARY}"
            hits[side] = await self._search(query, side, ctx, evidence)
        if variant:
            mismatch = check_fixed_spi(request, question, variant, self.profile, evidence)
            if mismatch is not None:
                ctx.trace.emit("compatibility_interface_check", code="fixed_spi",
                               chunk_ids=[cid for check in mismatch.checks for cid in check.chunk_ids])
                return mismatch
        article = ArticleEvidence.find(request, question, self.profile)
        if documented := self._documented_result(request, question, hits["controller"], article, ctx, evidence):
            return documented
        for side, device in devices.items():
            electrical = await self._search(f"{device.name} {device.revision or ''} {ELECTRICAL}", side, ctx, evidence)
            hits[side] = _interleaved_hits(hits[side], electrical)
        controller = await self._part("controller", request.controller, hits["controller"], ctx)
        target = await self._part("target", request.target, hits["target"], ctx)
        result = evaluate(request, controller, target)
        if (result.verdict == "insufficient_data" and request.adaptation == "allowed"
                and any(check.adapter_can_help for check in result.checks)):
            adapter_hits = await self._search(f"{request.adapter or ''} {ADAPTER}", "adapter", ctx, evidence)
            adapter = await self._part("adapter", Device(name=request.adapter) if request.adapter else None, adapter_hits, ctx)
            if adapter:
                result = evaluate(request, controller, target, adapter)
        if result.verdict == "insufficient_data":
            details = adapter_supply_checks(request, question, self.profile, evidence)
            details = details or documented_bus_checks(request, self.profile, evidence)
            if not details and article is not None:
                details = article.gaps(request, hits["controller"], evidence)
            if details:
                ctx.trace.emit("compatibility_partial_evidence", chunk_ids=list(dict.fromkeys(
                    cid for check in details for cid in check.chunk_ids)))
                proven = [check for check in result.checks if check.outcome != "unknown" or check.chunk_ids]
                result = replace(result, checks=[*details, *proven])
        return result

    def _documented_result(self, request: Request, question: str, controller_hits: dict[str, Evidence],
                           article: ArticleEvidence | None, ctx: ToolContext,
                           evidence: dict[str, Evidence]) -> Result | None:
        """Застосовує перевірені локальні докази до витягу загальних електричних характеристик."""
        mismatch = check_fixed_clock(request, question, self.profile, controller_hits, evidence)
        if mismatch is not None:
            ctx.trace.emit("compatibility_frequency_check", chunk_ids=[cid for check in mismatch.checks for cid in check.chunk_ids])
            return mismatch
        protocol = documented_protocol(request, question, self.profile, evidence)
        if protocol is not None:
            ctx.trace.emit("compatibility_protocol_check", verdict=protocol.verdict, chunk_ids=list(dict.fromkeys(
                cid for check in protocol.checks for cid in check.chunk_ids)))
            return protocol
        example = check_documented_example(request, question, self.profile, evidence)
        if example is None and article is not None:
            example = article.reproduced(request, question, evidence)
        if example is not None:
            ctx.trace.emit("compatibility_example_check", chunk_ids=list(dict.fromkeys(
                cid for check in example.checks for cid in check.chunk_ids)))
        return example


def _interleaved_hits(primary: dict[str, Evidence], electrical: dict[str, Evidence]) -> dict[str, Evidence]:
    """Залишає найвищі позиції з обох пошуків і вилучає повторні ID."""
    ordered = {}
    for pair in zip_longest(primary.values(), electrical.values()):
        for hit in pair:
            if hit is not None:
                ordered.setdefault(hit.chunk_id, hit)
    return ordered


def _response_format(schema) -> dict:
    """Повертає спільний формат для оцінки розміру й типізованого виклику."""
    return {"type": "json_schema", "json_schema": {
        "name": schema.__name__, "schema": schema.model_json_schema(), "strict": True,
    }}


def _verified_request(request: Request, question: str, cards: dict, trace: Trace, *, chunks=()) -> Request:
    """Звіряє явно вказану конфігурацію, коли модель повернула валідний, але неповний JSON."""
    options = PULLUP_OPTIONS.search(folded(question))
    if options is not None:
        voltages = list(dict.fromkeys(float(value.replace(",", ".")) for value in options.groups()))
        transaction = request.special_transaction
        if min(voltages) > 0 and not (transaction and folded(transaction) not in {"i2c", "sda", "scl"}
                                     and names(question, transaction)):
            explicit = explicit_comparison(question, cards, voltages)
            if explicit is not None:
                trace.emit("compatibility_request_verified", fields=["devices", "adapter", "speed_khz", "direct_voltages_v"])
                return explicit
    explicit = explicit_devices(question, cards, chunks)
    if explicit is None:
        return request
    same_devices = all(original and folded(original.name) == folded(known.name)
                       and (not original.revision or names(question, original.revision))
                       for original, known in ((request.controller, explicit.controller), (request.target, explicit.target)))
    if same_devices and request.interface == "i2c" and _check_numbers(request, question) is None:
        if request.speed_khz is None:
            request.speed_khz = explicit.speed_khz
        return request
    trace.emit("compatibility_request_verified", fields=["devices", "speed_khz"])
    return explicit


def _check_request(request: Request, question: str) -> Result | None:
    """Відділяє уточнення й непідтримуваний інтерфейс від оцінювання."""
    if request.interface == "other":
        return Result("unsupported", "Цей режим підтримує підключення двох пристроїв через I²C.")
    if request.interface == "unknown" or not re.search(r"[iі]\s*[2²]\s*[cс]", question, re.IGNORECASE):
        return Result("clarify", "Укажіть інтерфейс підключення. Для цього режиму потрібен I²C.")
    for role, device in (("контролера шини", request.controller), ("пристрою, що відповідає", request.target)):
        if not device or not names(question, device.name) or (device.revision and not names(question, device.revision)):
            return Result("clarify", f"Укажіть точну модель {role} та ревізію, якщо вона впливає на підключення.")
    if request.controller.name == request.target.name and request.controller.revision == request.target.revision:
        if not re.search(r"\b(?:дв[аі]|pair|two)\b", folded(question)):
            return Result("clarify", "Підтвердьте, що йдеться про два екземпляри однієї моделі, та задайте їхні ролі.")
    if request.adapter and not names(question, request.adapter):
        return Result("clarify", "Укажіть модель перетворювача або дозвольте пошук придатного рішення.")
    wording = folded(question)
    if DIRECT_ONLY.search(wording):
        request.adaptation = "direct_only"
    elif ALLOW_ADAPTER.search(wording):
        request.adaptation = "allowed"
    else:
        request.adaptation = "unspecified"
    if options := PULLUP_OPTIONS.search(wording):
        voltages = list(dict.fromkeys(float(value.replace(",", ".")) for value in options.groups()))
        if min(voltages) <= 0:
            return Result("clarify", "Укажіть додатні напруги підтягування для порівняння.")
        request.direct_voltages_v = voltages
    if address := HEX_ADDRESS.search(wording):
        number = int(address[1], 16)
        if not 0 <= number <= 127:
            return Result("clarify", "Укажіть адресу у 7-бітному форматі.")
        request.address = number
    request.speed_selectable = bool(SELECT_SPEED.search(wording))
    return _check_numbers(request, question)


def _check_numbers(request: Request, question: str) -> Result | None:
    """Виявляє числа, яких користувач не задав для цієї перевірки."""
    frequency = (request.speed_khz, ("Hz", "kHz", "MHz"), "kHz")
    buses = (request.bus, *request.adapter_buses)
    voltages = (request.controller.supply_v, request.target.supply_v, *request.direct_voltages_v,
                *(bus.voltage_v for bus in buses))
    inputs = [frequency, *((value, ("V", "mV"), "V") for value in voltages),
              *((bus.pullup_ohm, ("ohm", "kohm"), "ohm") for bus in buses),
              *((bus.capacitance_pf, ("pF", "nF"), "pF") for bus in buses)]
    address = request.address
    if address is not None and not (names(question, f"0x{address:x}") or names(question, str(address))):
        return Result("clarify", "Уточніть 7-бітну адресу пристрою.")
    if any(value is not None and not stated_number(question, value, units, expected) for value, units, expected in inputs):
        return Result("clarify", "Уточніть напруги, швидкість і параметри підтягування та їхні одиниці.")
    return None
