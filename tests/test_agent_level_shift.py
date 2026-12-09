"""Перевірки альтернатив підтягування та прив’язки рядків до джерел."""

import unittest
from datetime import date
from types import SimpleNamespace

from hardware_agent.compatibility.assessment import _check_request, _verified_request
from hardware_agent.compatibility.contracts import Device, Request
from hardware_agent.compatibility.level_shift import Datasheet, ABSOLUTE, ABSOLUTE_PIN, compare_pullups
from hardware_agent.compatibility.partial_evidence import documented_bus_checks
from hardware_agent.limits import Limits, Meter
from hardware_agent.tools.contracts import SourceCard
from hardware_agent.tools.dispatch import ToolContext
from hardware_agent.trace import Trace


def profile_for_tables(records: dict) -> SimpleNamespace:
    """Створює дозволені картки й сторінки з незалежних синтетичних таблиць."""
    cards, chunks = {}, []
    for model, pages in records.items():
        cards[model] = SourceCard(source_id=model, title=f"{model} datasheet", url=f"https://example.test/{model}")
        for index, (page, excerpt) in enumerate(pages):
            chunks.append(SimpleNamespace(aliases=[SimpleNamespace(source_id=model)], document_id=model,
                                          chunk_id=f"{model}-{index}", text=excerpt, page_start=page, page_end=page))
    return SimpleNamespace(cards=cards, chunks=chunks)


class LevelShiftTests(unittest.TestCase):
    """Відтворює обидва блокувальні варіанти й умови з точних таблиць."""

    def test_two_direct_options_and_grounded_translation(self):
        """Для двох напруг використовує різні докази й підтверджує лише описану адаптацію."""
        profile = profile_for_tables({
            "Ctrl10": [(5, "Standard mode (100 kbit/s)\nV IH | High-level input voltage | 0.8 × VDD | V")],
            "Sense20": [(8, "Absolute maximum ratings"),
                        (8, "Voltage at any interface pin | -0.2 | VDDIO + 0.25 | | V"),
                        (17, "The I²C slave interface. Connecting SEL to GND gives (0x29).\n"
                             "MODE must be connected to VDDIO to select I²C interface.\n"
                             "DATA: data (SDA)\nCLOCK: serial clock (SCL)")],
            "Buffer30": [(4, "Recommended operating conditions"),
                         (4, "Supply voltage, A-side bus | 1.1 2.2 | V\nSupply voltage, B-side bus | 2.5 4.0 | V"),
                         (5, "V ILC input voltage contention | SDAB | 0.35 | | V"),
                         (9, "Bidirectional buffer with level-shifting capabilities. "
                             "Active-high enable (EN) input with an internal pull-up to VCCB. "
                             "Each side of the repeater must have a pullup resistor. "
                             "Supports standard mode as well as fast mode I2C."),
                         (12, "A device on the B-side must be below 0.35 V.")],
        })
        request = Request(interface="i2c", controller=Device(name="Ctrl10", supply_v=3.3),
                          target=Device(name="Sense20", supply_v=1.8), direct_voltages_v=[3.3, 1.8],
                          speed_khz=100, address=0x29, adapter="Buffer30", adaptation="allowed")
        trace = Trace({})
        context = ToolContext(Meter(Limits()), trace, None, date(2026, 12, 8))
        evidence = {}
        answer = compare_pullups(request, profile, context, evidence)
        self.assertEqual(answer.verdict, "compatible_with_conditions", answer.checks)
        self.assertIn("2.05 В", answer.checks[0].detail)
        self.assertIn("2.64 В", answer.checks[1].detail)
        self.assertEqual([answer.checks[0].chunk_ids, answer.checks[1].chunk_ids], [("Sense20-1",), ("Ctrl10-0",)])
        self.assertIn("0.35 В", " ".join(check.detail for check in answer.checks))
        self.assertIn("0x29", " ".join(check.detail for check in answer.checks))
        self.assertIn("Buffer30-2", set(trace.events[-1]["chunk_ids"]))

    def test_absolute_bound_needs_same_document_heading_and_model(self):
        """Відсіює відповідь зі схожої моделі та рядок без заголовка застосовної таблиці."""
        profile = profile_for_tables({"Sense20": [(2, "Absolute maximum ratings"),
                                                   (3, "Voltage at any interface pin | VDDIO + 0.25 | V")],
                                      "Sense20B": [(3, "Absolute maximum ratings\n"
                                                       "Voltage at any interface pin | VDDIO + 0.3 | V")]})
        evidence = {}
        book = Datasheet(Device(name="Vendor Sense20", supply_v=1.8), profile, evidence)
        self.assertIsNone(book.find(ABSOLUTE_PIN, heading=ABSOLUTE))
        self.assertEqual(evidence, {})

    def test_bus_explanation_distinguishes_typical_current_and_firmware_address(self):
        """Цитує робочий режим, типове значення і межі його застосовності."""
        profile = profile_for_tables({
            "Ctrl10": [(3, "Standard mode (100 kbit/s) supported by the I2C peripheral."),
                       (4, "Parameter | Description | Min | Typ | Max | Unit\n"
                           "I OL | Low-level sink current (VDD = 3.0 V, VOL = 0.35 V, PAD_DRIVER = 2) | — | 19 | — | mA")],
            "Sense20": [(7, "I2C bus supports dual slave addressing (7-bit only)."),
                        (9, "Table 12. SCL frequency (f = 36 MHz, V = 3.0 V)"),
                        (9, "f (kHz) | I2C_CCR\n100 | 0x00B4")],
        })
        request = Request(interface="i2c", controller=Device(name="Ctrl10"), target=Device(name="Sense20"),
                          speed_khz=100, address=0x53)
        evidence = {}
        checks = documented_bus_checks(request, profile, evidence)
        self.assertEqual(set(evidence), {"Ctrl10-0", "Ctrl10-1", "Sense20-0", "Sense20-2"})
        self.assertTrue(any("19 мА" in check.detail and "Typ" in check.detail for check in checks))
        self.assertTrue(any("0x53" in check.detail and "прошивці" in check.detail and check.outcome == "unknown"
                            for check in checks))
        self.assertTrue(any("гарантован" in check.detail and check.outcome == "unknown" for check in checks))
        profile.chunks[1].text = profile.chunks[1].text.replace("Min | Typ", "Typ | Min")
        self.assertEqual(documented_bus_checks(request, profile, {}), [])

    def test_explicit_devices_recover_incomplete_structured_request(self):
        """Відновлює пропущені моделлю ролі за явними назвами з дозволеного каталогу."""
        cards = profile_for_tables({"Ctrl10": [], "Sense20": [], "Buffer30": []}).cards
        question = ("Ctrl10 на 3,3 В керує I²C, а відповідач — Sense20 на 1,8 В. "
                    "100 кГц, адреса 0x29. Підтягування до 3,3 В або до 1,8 В. Дозволено перетворювач Buffer30.")
        trace = Trace({})
        recovered = _verified_request(Request(interface="i2c"), question, cards, trace)
        self.assertIsNone(_check_request(recovered, question))
        self.assertEqual((recovered.controller.name, recovered.target.name, recovered.adapter),
                         ("Ctrl10", "Sense20", "Buffer30"))
        self.assertEqual((recovered.controller.supply_v, recovered.target.supply_v), (3.3, 1.8))
        self.assertEqual(recovered.direct_voltages_v, [3.3, 1.8])
        self.assertEqual(recovered.address, 0x29)
        self.assertEqual(trace.events[0]["event"], "compatibility_request_verified")

    def test_board_names_and_roles_can_be_confirmed_from_article_text(self):
        """Розрізняє багатослівну плату, цифровий модуль і їхні згадки в назві статті."""
        profile = profile_for_tables({"Article": [(1, "Atlas Pico керує LCD 1602B через I2C")]})
        questions = (
            "Чи може Atlas Pico як контролер керувати LCD 1602B як відповідачем по I²C?",
            "Потрібен LCD 1602B із матеріалу «Atlas Pico і LCD 1602B», а контролером I²C буде Atlas Pico.",
        )
        for question in questions:
            with self.subTest(question=question):
                parsed = _verified_request(Request(interface="i2c"), question, profile.cards, Trace({}),
                                           chunks=profile.chunks)
                self.assertIsNone(_check_request(parsed, question))
                self.assertEqual((parsed.controller.name, parsed.target.name), ("Atlas Pico", "LCD 1602B"))
                self.assertIsNone(parsed.speed_khz)

    def test_explicit_role_conflict_does_not_assign_a_target(self):
        """Два явно названі контролери не дають підстав самостійно змінити роль."""
        profile = profile_for_tables({"Ctrl10": [], "Ctrl20": []})
        question = "Ctrl10 — контролер I²C, Ctrl20 — контролер I²C."
        request = Request(interface="i2c")
        self.assertIs(_verified_request(request, question, profile.cards, Trace({}), chunks=profile.chunks), request)
        self.assertEqual(_check_request(request, question).status, "clarify")
