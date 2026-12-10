"""Сценарне приймання режиму сумісності без мережі та зовнішніх моделей."""

import json
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from pydantic import ValidationError

from hardware_agent.cli import main, parser
from hardware_agent.compatibility.assessment import COMPATIBILITY_LIMITS, PROMPT, Assessment
from hardware_agent.compatibility.contracts import Extraction, render
from hardware_agent.limits import ContractFailure
from hardware_agent.model import Decision
from hardware_agent.tools.contracts import Evidence, SourceCard
from hardware_rag.artifacts import read_json
from hardware_rag.config import ROOT

DATA = ROOT / "evals/hw3"
CASES = read_json(DATA / "compatibility-cases.json")["cases"]
FIXTURES = read_json(DATA / "compatibility-fixtures.json")
CONTROLLER, TARGET, ADAPTER = "Example-A1", "Example-B1", "Example-LS1"


def document(model: str, rows: dict, document_id: str | None = None) -> tuple[Evidence, list[dict]]:
    """Готує синтетичний уривок і зафіксований витяг моделі."""
    key = document_id or model
    card = SourceCard(source_id=key, title=f"{model} datasheet", url=f"https://example.test/{key}")
    hit = Evidence(chunk_id=key, doc_id=key, source=card, page_start=4, page_end=4,
                   text="\n".join(row[2] for row in rows.values()))
    facts = [{"parameter": parameter, "value": value, "unit": unit, "quote": quote, "chunk_id": key}
             for parameter, (value, unit, quote) in rows.items()]
    for fact in facts:
        if fact["parameter"] == "sink":
            fact["at_vol_v"] = 0.4
    return hit, facts


class Scenario:
    """Відтворює модель і пошук за виданими локальними контрольними документами."""

    name = "scripted-i2c"

    def __init__(self, case: str):
        """Застосовує одну контрольовану зміну до базового сценарію."""
        self.case = case
        self.queries = []
        self.model_inputs = []
        self.question = (f"I2C. {CONTROLLER} — контролер, {TARGET} — відповідач. "
                         "Живлення обох 3,3 В. 100 кГц, підтягування 3,3 В по 4,7 кОм, до 100 пФ. "
                         "Тільки пряме підключення.")
        bus = {"voltage_v": 3.3, "pullup_ohm": 4700, "capacitance_pf": 100}
        self.parsed = {"interface": "i2c", "controller": {"name": CONTROLLER, "supply_v": 3.3},
                       "target": {"name": TARGET, "supply_v": 3.3}, "speed_khz": 100,
                       "bus": bus, "adaptation": "direct_only"}
        first = {**FIXTURES["base"], **FIXTURES["controller"]}
        second = {**FIXTURES["base"], **FIXTURES["target"]}
        if case in {"translator", "missing_translator"}:
            second.update(FIXTURES["low_voltage"])
            self.parsed["target"]["supply_v"] = 1.8
            self.parsed["adaptation"] = "allowed"
            self.parsed["adapter_buses"] = [bus, {**bus, "voltage_v": 1.8}]
            self.question = (f"I2C. {CONTROLLER} — контролер 3,3 В, {TARGET} — відповідач 1,8 В. "
                             "100 кГц, пряме підтягування 3,3 В по 4,7 кОм, до 100 пФ. "
                             "Дозволено перетворювач. Підтягування сегментів 3,3 В і 1,8 В по 4,7 кОм, до 100 пФ.")
        if case == "fixed_frequency":
            second["speed"] = [50, "kHz", "Maximum I2C speed 50 kHz."]
        if case == "missing_variant":
            self.parsed["target"] = None
            self.question = self.question.replace(TARGET, "невідомий модуль")
        self.first, self.first_facts = document(CONTROLLER, first)
        self.second, self.second_facts = document(TARGET, second)
        self.adapter, self.adapter_facts = document(ADAPTER, FIXTURES["adapter"])
        self.other, other_facts = document("Example-B2", second)
        self.conflict, conflict_facts = document(TARGET, {"speed": [50, "kHz", "Maximum I2C speed 50 kHz."]},
                                                 "alternative")
        if case == "similar_model":
            self.second_facts = other_facts
        if case == "conflicting_limit":
            self.second_facts.extend(conflict_facts)
        if case == "unsupported_facts":
            for fact in self.second_facts:
                if fact["parameter"] == "speed":
                    fact["value"] = 400
                if fact["parameter"] == "signal_max":
                    fact["chunk_id"] = "unknown"
                if fact["parameter"] == "vol":
                    fact["quote"] = "I2C VOL 0.55 V."
        hits = (self.first, self.second, self.other, self.conflict, self.adapter)
        self.profile = SimpleNamespace(cards={hit.source.source_id: hit.source for hit in hits})

    async def request(self, args) -> dict:
        """Повертає заплановану видачу для кожного пошуку."""
        self.queries.append(args.query)
        if args.query.startswith(CONTROLLER):
            hits = [self.first]
        elif args.query.startswith(TARGET):
            if self.case == "retrieval_error":
                raise ContractFailure("retrieval_unavailable")
            hits = [self.other] if self.case == "similar_model" else [self.second]
            if self.case == "conflicting_limit":
                hits.append(self.conflict)
        else:
            hits = [self.adapter] if self.case == "translator" else []
        return {"hits": [hit.model_dump() for hit in hits]}

    async def decide(self, messages, tools, _timeout, _max_tokens, *, response_schema=None) -> Decision:
        """Підставляє структуру й факти без доступу до очікуваного вердикту."""
        data = json.loads(messages[-1]["content"])
        if response_schema is None or response_schema["json_schema"]["name"] != (
                "Request" if data["stage"] == "request" else "Extraction"):
            raise AssertionError("Відсутня схема для поточного етапу")
        self.model_inputs.append((data, tools))
        if data["stage"] == "request":
            response = self.parsed
        else:
            model, facts = {"controller": (CONTROLLER, self.first_facts), "target": (TARGET, self.second_facts),
                            "adapter": (ADAPTER, self.adapter_facts)}[data["side"]]
            response = {"model": model, "facts": facts}
        return Decision(usage=150, model=self.name, content=json.dumps(response))

    def service(self) -> Assessment:
        """Створює той самий обробник, який використовує CLI."""
        return Assessment(self, self, self.profile, ROOT / PROMPT, {"profile_id": "synthetic"})


class CompatibilityTests(unittest.IsolatedAsyncioTestCase):
    """Перевіряє результати, вирішальні цитати та зупинки режиму."""

    async def test_acceptance_matrix(self):
        """Відтворює A01–A09, відділяючи чернетку реального еталона."""
        for case in CASES:
            if case["status"] == "provisional":
                continue
            with self.subTest(case=case["id"]):
                scenario = Scenario(case["scenario"])
                result, evidence, trace = await scenario.service().ask(scenario.question)
                self.assertEqual(result.status, case["status"])
                self.assertEqual(result.verdict, case["verdict"], render(result, evidence, str))
                trace_text = json.dumps(trace, ensure_ascii=False)
                self.assertNotIn(scenario.question, trace_text)
                self.assertNotIn(scenario.first.text, trace_text)
                self.assertTrue(all(not tools and "verdict" not in data for data, tools in scenario.model_inputs))
                if result.status == "completed":
                    self.assertTrue(scenario.queries[0].startswith(CONTROLLER))
                    self.assertTrue(scenario.queries[1].startswith(TARGET))
                cited = {key for check in result.checks for key in check.chunk_ids}
                if result.verdict in {"compatible_direct", "compatible_with_conditions", "incompatible"}:
                    self.assertTrue({CONTROLLER, TARGET} <= cited)
                if result.verdict == "compatible_with_conditions":
                    self.assertIn(ADAPTER, cited)
                if case["id"] == "A04":
                    self.assertNotIn("Example-B2", cited)
                    self.assertFalse(any(data.get("side") == "target" for data, _ in scenario.model_inputs))
                if case["id"] == "A06":
                    self.assertTrue(any("суперечать" in check.detail for check in result.checks))
                if case["id"] == "A09":
                    for rejection in ("unseen_citation", "unsupported_value", "quote_mismatch"):
                        self.assertIn(rejection, trace_text)

    async def test_limit_stops_after_first_search_without_verdict(self):
        """Вичерпання спроб лишає доступні докази й не дає вердикту."""
        scenario = Scenario("direct")
        limits = replace(COMPATIBILITY_LIMITS, steps=2)
        result, evidence, trace = await scenario.service().ask(scenario.question, limits)
        self.assertEqual(result.status, "unavailable")
        self.assertIsNone(result.verdict)
        self.assertIn(CONTROLLER, evidence)
        self.assertEqual(trace["events"][-1]["reason"], "step_limit")

    def test_extraction_bounds_fact_count_and_citation_width(self):
        """Фіксує обидві межі в локальному валідаторі та JSON Schema провайдера."""
        schema = Extraction.model_json_schema()
        self.assertEqual(schema["properties"]["facts"]["maxItems"], 18)
        properties = schema["$defs"]["Fact"]["properties"]
        self.assertEqual(properties["quote"]["maxLength"], 160)
        self.assertEqual(properties["identity_quote"]["anyOf"][0]["maxLength"], 160)
        fact = Scenario("direct").first_facts[0]
        for facts in ([{**fact, "quote": "a" * 161}], [{**fact, "identity_quote": "a" * 161}], [fact] * 19):
            with self.subTest(facts=len(facts)), self.assertRaises(ValidationError):
                Extraction.model_validate({"model": CONTROLLER, "facts": facts})

    async def test_validation_trace_distinguishes_syntax_and_schema_without_raw_content(self):
        """Записує коди Pydantic і зупиняє пошук, коли розбір запиту не вдався."""
        cases = (("{invalid_marker", "json_invalid"),
                 ('{"interface":"i2c","extra":"invalid_marker"}', "extra_forbidden"))
        for raw, error in cases:
            with self.subTest(error=error):
                scenario = Scenario("direct")
                scenario.decide = AsyncMock(return_value=Decision(content=raw))
                result, _, trace = await scenario.service().ask(scenario.question)
                event = next(item for item in trace["events"] if item["event"] == "answer_error")
                self.assertEqual(event["validation_types"], [error])
                self.assertEqual(result.status, "unavailable")
                self.assertEqual(scenario.queries, [])
                self.assertNotIn("invalid_marker", json.dumps(trace))

    async def test_explicit_other_interface(self):
        """Непідтримуваний інтерфейс повертає службовий стан без пошуку."""
        scenario = Scenario("direct")
        scenario.parsed["interface"] = "other"
        result, _, _ = await scenario.service().ask(f"{CONTROLLER} і {TARGET} через UART")
        self.assertEqual((result.status, result.verdict), ("unsupported", None))
        self.assertEqual(scenario.queries, [])

    async def test_selectable_speed_uses_documented_common_rate(self):
        """Явний дозвіл дає змогу обрати підтверджену спільну швидкість."""
        scenario = Scenario("direct")
        scenario.parsed.pop("speed_khz")
        question = scenario.question.replace("100 кГц, ", "Обери швидкість, ")
        result, _, _ = await scenario.service().ask(question)
        self.assertEqual(result.verdict, "compatible_direct")
        self.assertIn("100 кГц", result.message)

    async def test_fixed_clock_uses_only_applicable_timing_table(self):
        """Перевіряє межу точної моделі поза видачею та випадок із вищим режимом."""
        for higher_mode in (False, True):
            with self.subTest(higher_mode=higher_mode):
                scenario = Scenario("direct")
                scenario.parsed["speed_khz"] = 800
                question = scenario.question.replace("100 кГц", "фіксовано 800 кГц")
                scenario.first = scenario.first.model_copy(update={
                    "text": "I2C Controller. Up to 800 kbit/s (constrained by SCL and SDA pull-up strength).",
                })
                target_alias = SimpleNamespace(source_id=TARGET)
                other_alias = SimpleNamespace(source_id=scenario.other.source.source_id)
                scenario.profile.chunks = [
                    SimpleNamespace(aliases=[target_alias], page_start=6, page_end=6, document_id=TARGET,
                                    chunk_id="clock-table", text="Table 3. I2C characteristics."),
                    SimpleNamespace(aliases=[target_alias], page_start=6, page_end=6, document_id=TARGET,
                                    chunk_id="clock-note", text="350 kHz maximum I2C fast mode clock."),
                    SimpleNamespace(aliases=[other_alias], page_start=6, page_end=6, document_id=scenario.other.doc_id,
                                    chunk_id="other-model-clock", text="I2C characteristics. 200 kHz maximum I2C fast mode clock."),
                ]
                if higher_mode:
                    scenario.profile.chunks[0].text += " Fast-mode Plus also supported."
                result, evidence, trace = await scenario.service().ask(question)
                selected = [e for e in trace["events"] if e["event"] == "compatibility_frequency_check"]
                if higher_mode:
                    self.assertEqual(selected, [])
                    self.assertNotIn("clock-note", evidence)
                    continue
                self.assertEqual((result.status, result.verdict), ("completed", "incompatible"))
                self.assertEqual(selected[0]["chunk_ids"], [CONTROLLER, "clock-note"])
                self.assertNotIn("other-model-clock", evidence)
                self.assertIn("підтягування SDA і SCL", result.checks[0].detail)
                self.assertIn("350 кГц", result.checks[1].detail)
                self.assertIn("800 кГц", result.checks[1].detail)
                self.assertEqual([data["stage"] for data, _ in scenario.model_inputs], ["request"])

    async def test_known_devices_are_searched_when_speed_is_unstated(self):
        """Для відомих пристроїв пошук передує повідомленню про брак швидкості."""
        scenario = Scenario("direct")
        scenario.parsed.pop("speed_khz")
        result, _, _ = await scenario.service().ask(scenario.question.replace("100 кГц, ", ""))
        self.assertEqual((result.status, result.verdict), ("completed", "insufficient_data"))
        self.assertTrue(scenario.queries[0].startswith(CONTROLLER))
        self.assertTrue(scenario.queries[1].startswith(TARGET))
        self.assertTrue(any("швидкість" in check.label for check in result.checks))

    async def test_missing_model_fields_are_recovered_before_search(self):
        """Порожні поля валідної відповіді не зупиняють пошук названих пристроїв."""
        scenario = Scenario("direct")
        scenario.parsed = {"interface": "i2c"}
        scenario.question = scenario.question.replace("підтягування 3,3 В", "підтягування до 3,3 В")
        result, _, trace = await scenario.service().ask(scenario.question)
        self.assertEqual(result.verdict, "compatible_direct")
        self.assertTrue(scenario.queries[0].startswith(CONTROLLER))
        self.assertTrue(scenario.queries[1].startswith(TARGET))
        self.assertTrue(any(event["event"] == "compatibility_request_verified" for event in trace["events"]))

    async def test_fact_context_keeps_ranked_evidence_within_limit(self):
        """За довгої видачі обидва пакети фактів лишаються в бюджеті."""
        scenario = Scenario("direct")
        extras = [scenario.second.model_copy(update={"chunk_id": f"extra-{index}",
                                                      "text": "Довгий уривок. " * 100})
                  for index in range(9)]

        async def search(args):
            """Розкладає десять уривків між двома пошуками для відповідача."""
            if args.query.startswith(CONTROLLER):
                hits = [scenario.first]
            elif "maximum clock" in args.query:
                hits = [scenario.second, *extras[:4]]
            else:
                hits = extras[4:]
            return {"hits": [hit.model_dump() for hit in hits]}

        scenario.request = search
        limits = replace(COMPATIBILITY_LIMITS, context_tokens=12000)
        result, evidence, trace = await scenario.service().ask(scenario.question, limits)
        self.assertEqual((result.status, result.verdict), ("completed", "compatible_direct"))
        target = next(event for event in trace["events"]
                      if event["event"] == "compatibility_fact_context" and event["side"] == "target")
        self.assertGreater(target["omitted"], 0)
        self.assertEqual(target["included"][0], TARGET)
        data = next(data for data, _ in scenario.model_inputs if data.get("side") == "target")
        self.assertEqual([hit["chunk_id"] for hit in data["hits"]], target["included"])
        self.assertNotIn("url", data["hits"][0])
        self.assertEqual(len(evidence), 11)

    async def test_target_search_uses_named_spi_variant_article(self):
        """Явно названа стаття потрапляє до пошуку й пакета фактів відповідача."""
        scenario = Scenario("direct")
        title = f"Дисплей {TARGET} версія з SPI"
        card = scenario.second.source.model_copy(update={"title": title})
        scenario.second = scenario.second.model_copy(update={"source": card})
        scenario.profile.cards[TARGET] = card
        request = scenario.request

        async def search(args):
            """Віддає статтю лише за її повною назвою."""
            if args.query == title:
                return {"hits": [scenario.second.model_dump()]}
            if args.query.startswith(TARGET):
                return {"hits": []}
            return await request(args)

        scenario.request = AsyncMock(side_effect=search)
        question = scenario.question + f" Маю модуль {TARGET} у SPI-версії зі статті «{title}»."
        await scenario.service().ask(question)
        self.assertEqual(scenario.request.await_args_list[1].args[0].query, title)
        data = next(data for data, _ in scenario.model_inputs if data.get("side") == "target")
        self.assertEqual([hit["title"] for hit in data["hits"]], [title])

    async def test_fixed_spi_variant_returns_cited_incompatibility(self):
        """Перевіряє саме фіксовану SPI-збірку за входами з названої статті."""
        scenario = Scenario("direct")
        title = f"Дисплей {TARGET} версія з SPI"
        card = scenario.second.source.model_copy(update={"title": title})
        variant = scenario.second.model_copy(update={"source": card, "text": "Дисплей має входи SPI: CS, SCK, MOSI."})
        scenario.profile.cards[TARGET] = card
        alias = SimpleNamespace(source_id=TARGET, format="html")
        scenario.profile.chunks = [SimpleNamespace(document_id=variant.doc_id, chunk_id="other-version",
                                                   text="Ця схема є в версії плати з I2C інтерфейсом.",
                                                   aliases=(alias,))]
        scenario.profile.mask = str
        request = scenario.request

        async def search(args):
            """Повертає дозволену статтю для точного запиту про варіант."""
            return {"hits": [variant.model_dump()]} if args.query == title else await request(args)

        scenario.request = search
        question = scenario.question + f" Модуль {TARGET} зі статті «{title}». Залишаю SPI."
        result, evidence, _ = await scenario.service().ask(question)
        self.assertEqual(result.verdict, "incompatible")
        self.assertEqual([data["stage"] for data, _ in scenario.model_inputs], ["request"])
        self.assertTrue(any("CS, SCK і MOSI" in check.detail and check.chunk_ids == (TARGET,)
                            for check in result.checks))
        self.assertTrue(any(check.chunk_ids == ("other-version",) for check in result.checks))
        self.assertEqual(evidence["other-version"].source, card)
        _, _, trace = await scenario.service().ask(question.replace("Залишаю SPI", "Не залишаю SPI"))
        self.assertFalse(any(event["event"] == "compatibility_interface_check" for event in trace["events"]))

    async def test_absolute_maximum_is_not_a_working_limit(self):
        """Заголовок абсолютного максимуму не дає позитивного робочого висновку."""
        scenario = Scenario("direct")
        scenario.second = scenario.second.model_copy(update={"text": "Absolute Maximum Ratings\n" + scenario.second.text})
        result, _, trace = await scenario.service().ask(scenario.question)
        self.assertEqual(result.verdict, "insufficient_data")
        self.assertIn("absolute_maximum", json.dumps(trace))

    async def test_open_drain_qualification_is_not_an_explicit_denial(self):
        """Фраза про тип реалізації виходу не означає відсутність режиму."""
        scenario = Scenario("direct")
        quote = "I2C pins are not true open-drain."
        scenario.second = scenario.second.model_copy(update={"text": scenario.second.text + "\n" + quote})
        for fact in scenario.second_facts:
            if fact["parameter"] == "open_drain":
                fact.update(value=False, quote=quote)
        result, _, _ = await scenario.service().ask(scenario.question)
        self.assertEqual(result.verdict, "insufficient_data")

    async def test_unknown_source_is_filtered_before_events_and_model(self):
        """Уривок з-поза профілю не потрапляє до моделі, доказів чи trace."""
        scenario = Scenario("direct")
        scenario.profile.cards.pop(TARGET)
        result, evidence, trace = await scenario.service().ask(scenario.question)
        self.assertEqual(result.verdict, "insufficient_data")
        self.assertNotIn(TARGET, evidence)
        self.assertNotIn(TARGET, json.dumps(trace))
        self.assertNotIn(scenario.second.source.url, json.dumps(scenario.model_inputs))

    def test_compatibility_is_explicit_and_only_for_ask(self):
        """CLI залишає попередні типові режими та додає окремий вибір."""
        cli = parser()
        self.assertEqual(cli.parse_args(["ask", "q"]).mode, "corpus")
        self.assertEqual(cli.parse_args(["chat"]).mode, "dialogue")
        self.assertEqual(cli.parse_args(["ask", "--mode", "compatibility", "q"]).mode, "compatibility")

    def test_cli_uses_the_worker_without_opening_feedback_storage(self):
        """Нормальна точка входу друкує вердикт і закриває локальні адаптери."""
        scenario = Scenario("direct")
        scenario.profile.identity, scenario.profile.id, scenario.profile.mask = {}, "test", str
        scenario.close = AsyncMock()
        worker_close = Mock()
        worker = SimpleNamespace(request=scenario.request, close=worker_close)
        output = StringIO()
        with (patch("hardware_agent.cli.load_dotenv"),
              patch("hardware_agent.cli.load_profile", return_value=scenario.profile),
              patch("hardware_agent.cli.checked_catalog"),
              patch("hardware_agent.cli.read_json", return_value={"index_id": "stub"}),
              patch("hardware_agent.cli.local_model", return_value=scenario),
              patch("hardware_agent.cli.SearchWorker", return_value=worker),
              patch("hardware_agent.cli.FeedbackStore", side_effect=AssertionError("Сховище не потрібне")),
              redirect_stdout(output)):
            code = main(["ask", "--mode", "compatibility", scenario.question])
        self.assertEqual(code, 0)
        self.assertIn("Сумісні напряму", output.getvalue())
        worker_close.assert_called_once_with()
        scenario.close.assert_awaited_once_with()
