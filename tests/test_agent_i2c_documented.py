"""Контроль загальних правил I²C на вигаданих моделях, джерелах та умовах."""

import unittest

from hardware_agent.compatibility.article_evidence import ArticleEvidence
from hardware_agent.compatibility.assessment import _check_request, _verified_request
from hardware_agent.compatibility.contracts import Device, Request
from hardware_agent.compatibility.frequency import check_fixed_clock
from hardware_agent.compatibility.protocol import documented_protocol
from hardware_agent.trace import Trace
from test_agent_level_shift import profile_for_tables


def protocol_request(**kwargs) -> Request:
    """Задає ролі двох вигаданих компонентів і приймає явні умови тесту."""
    return Request(interface="i2c", controller=Device(name="Ctrl-41"), target=Device(name="Sensor-28"), **kwargs)


class DocumentedI2CTests(unittest.TestCase):
    """Перевіряє докази й межі застосовності до сценарію."""

    def test_numeric_name_keeps_both_roles(self):
        """Чиста цифра моделі відновлюється в контексті назви, а частота не стає моделлю."""
        profile = profile_for_tables({"Assembly": [(1, "Atlas Pico керує Panel 2408 через I2C на 200 кГц")]})
        question = "Atlas Pico — контролер I²C, Panel 2408 — відповідач. Частота 200 кГц."
        request = _verified_request(Request(interface="i2c"), question, profile.cards, Trace({}), chunks=profile.chunks)
        self.assertIsNone(_check_request(request, question))
        self.assertEqual((request.controller.name, request.target.name, request.speed_khz), ("Atlas Pico", "Panel 2408", 200))

    def test_dimensions_do_not_displace_component(self):
        """Зберігає підтверджену модель, коли наступне число є частиною розміру панелі."""
        profile = profile_for_tables({"Assembly": [(1, "Atlas Pico connects to Shade12 over I2C")]})
        question = "Atlas Pico — контролер I²C, Shade12 128×64 — відповідач."
        request = _verified_request(Request(interface="i2c"), question, profile.cards, Trace({}), chunks=profile.chunks)
        self.assertIsNone(_check_request(request, question))
        self.assertEqual((request.controller.name, request.target.name), ("Atlas Pico", "Shade12"))

    def test_named_article_requires_recorded_operation_and_unchanged_build(self):
        """Перелік деталей сам по собі не підтверджує роботу, а змінена схема потребує окремої оцінки."""
        records = {"Assembly": [(1, "Parts list\n\nCtrl-41\n\nSensor-28 with I2C"),
                                (2, "During the test the assembled device displayed all frames correctly.")]}
        profile = profile_for_tables(records)
        profile.mask = str
        question = "Відтворюю пряме підключення з «Assembly datasheet»."
        request = protocol_request()
        article = ArticleEvidence.find(request, question, profile)
        evidence = {}
        reproduced = article.reproduced(request, question, evidence)
        self.assertEqual(reproduced.verdict, "compatible_direct")
        self.assertEqual(set(evidence), {"Assembly-0", "Assembly-1"})
        self.assertIsNone(article.reproduced(protocol_request(speed_khz=100), question, {}))
        self.assertIsNone(article.reproduced(request, question + " Хочу змінити частоту.", {}))
        direct_question = ('Відтворюю збірку з «Assembly datasheet». Ctrl-41 — контролер I²C, '
                           'Sensor-28 — відповідач. Окремого моста в тестовій конфігурації немає.')
        self.assertIsNone(_check_request(request, direct_question))
        self.assertEqual(request.adaptation, "direct_only")
        self.assertEqual(article.reproduced(request, direct_question, {}).verdict, "compatible_direct")
        profile.chunks[1].text = "During the test the display failed to start."
        self.assertIsNone(ArticleEvidence.find(request, question, profile).reproduced(request, question, {}))
        gaps = article.gaps(request, {}, {})
        self.assertIn("підтягування", gaps[-1].detail)

    def test_named_article_preserves_interface_despite_unrelated_uncertainty(self):
        """Часткове джерело підтверджує інтерфейс, коли інше речення описує невідому напругу."""
        profile = profile_for_tables({"Assembly": [(1, "The module uses Sensor-28. It communicates over I2C. "
                                                      "The supply was not measured.")]})
        profile.mask = str
        article = ArticleEvidence.find(protocol_request(), 'Чи підходить модуль із «Assembly datasheet»?', profile)
        self.assertIsNotNone(article)
        profile.chunks[0].text = "The module uses Sensor-28. It does not support I2C."
        self.assertIsNone(ArticleEvidence.find(protocol_request(), 'Модуль із «Assembly datasheet»', profile))

    def test_prose_example_preserves_variant_and_observed_function(self):
        """Наводить рядок потрібного модуля й фактичне спостереження замість загальної оцінки."""
        profile = profile_for_tables({"Assembly": [
            (1, "Parts list:\n\nCtrl-41\n\nI2C 96×32 Sensor-28 panel\n\nSPI 64×16 Sensor-29 panel"),
            (2, "In the assembled enclosure, during the test the display showed battery status."),
        ]})
        profile.mask = str
        question = 'Відтворюю пряме підключення з «Assembly datasheet».'
        request = protocol_request()
        result = ArticleEvidence.find(request, question, profile).reproduced(request, question, {})
        self.assertIn("I2C 96×32 Sensor-28 panel", result.checks[0].detail)
        self.assertNotIn("64×16", result.checks[0].detail)
        self.assertIn("the display showed battery status", result.checks[1].detail)
        self.assertEqual(result.checks[1].chunk_ids, ("Assembly-1",))

    def test_partial_article_identifies_only_unambiguous_original_controller(self):
        """Прив’язує приклад до плати зі статті та пропускає висновок за двох можливих плат."""
        text = ("Parts list:\n\nControlKit R2 RISC-V MCX118\n\nI2C Sensor-28 panel\n\n"
                "The wiring connects the modules to the controller.")
        profile = profile_for_tables({"Assembly": [(1, text)]})
        profile.mask = str
        request = protocol_request()
        question = 'Модуль із «Assembly datasheet» підключаю до іншого контролера.'
        article = ArticleEvidence.find(request, question, profile)
        gaps = article.gaps(request, {}, {})
        self.assertIn("ControlKit R2", gaps[0].detail)
        self.assertEqual(gaps[0].chunk_ids, ("Assembly-0",))
        profile.chunks[0].text = text.replace("I2C Sensor-28", "SecondBoard ARM F3\n\nI2C Sensor-28")
        article = ArticleEvidence.find(request, question, profile)
        self.assertNotIn("ControlKit R2", article.gaps(request, {}, {})[0].detail)

    def test_fast_mode_details_accept_mode_before_limit_on_the_table_page(self):
        """Зберігає окремий доказ відповідача й відхиляє таку саму фразу з іншої сторінки."""
        profile = profile_for_tables({
            "Ctrl-41": [(1, "I2C controller implemented in software reaches 125 kHz maximum.")],
            "Sensor-28": [(2, "Fast mode I2C\n"), (2, "Use the prescribed divider for the I2C fast\nmode "
                                                        "maximum clock frequency of 300 kHz.")],
        })
        question = "Використовую програмну реалізацію. SCL фіксовано 250 кГц."
        result = check_fixed_clock(protocol_request(speed_khz=250), question, profile, {}, {})
        self.assertEqual(result.verdict, "incompatible")
        self.assertIn("300 кГц", result.checks[1].detail)
        self.assertEqual(result.checks[1].chunk_ids, ("Sensor-28-1",))
        profile.chunks[-1].page_start = 3
        result = check_fixed_clock(protocol_request(speed_khz=250), question, profile, {}, {})
        self.assertEqual(len(result.checks), 1)

    def test_clock_limit_depends_on_selected_implementation(self):
        """Частотна межа програмної реалізації не поширюється на інший режим чи модель."""
        profile = profile_for_tables({
            "Ctrl-41": [(1, "I2C controller implemented in software reaches 125 kHz maximum.")],
            "Sensor-28": [(1, "Table 1. Fast-mode I2C. 350 kHz maximum I2C fast mode clock.")],
        })
        request = protocol_request(speed_khz=250)
        question = "Використовую програмну реалізацію. SCL фіксовано 250 кГц."
        evidence = {}
        answer = check_fixed_clock(request, question, profile, {}, evidence)
        self.assertEqual(answer.verdict, "incompatible")
        self.assertIn("125 кГц", answer.checks[0].detail)
        self.assertEqual(set(evidence), {"Ctrl-41-0", "Sensor-28-0"})
        self.assertIsNone(check_fixed_clock(request, "SCL фіксовано 250 кГц.", profile, {}, {}))

    def test_family_manual_needs_subject_and_limit_on_same_page(self):
        """Приймає межу без номера моделі в назві документа за опори на тій самій сторінці."""
        profile = profile_for_tables({"AtlasFamily": [
            (3, "I2C: Ctrl-41 has two I2C controllers."),
            (3, "I2C controller implemented in software reaches 125 kHz maximum."),
            (6, "I2C controller implemented in software reaches 800 kHz maximum."),
        ]})
        request = protocol_request(speed_khz=250)
        question = "Інтерфейс у програмній реалізації. SCL фіксовано 250 кГц."
        evidence = {}
        result = check_fixed_clock(request, question, profile, {}, evidence)
        self.assertEqual(result.verdict, "incompatible")
        self.assertEqual(set(evidence), {"AtlasFamily-0", "AtlasFamily-1"})
        profile.chunks[0].page_start = 2
        self.assertIsNone(check_fixed_clock(request, question, profile, {}, {}))

    def test_unavailable_address_requires_complete_set(self):
        """Бітовий шаблон і вичерпний список відрізняються від одного прикладу адреси."""
        for text in ("The 7-bit target address is 01001xx. The 5 MSB bits are fixed.",
                     "The only supported 7-bit addresses are 0x24, 0x25, 0x26 and 0x27."):
            with self.subTest(text=text):
                profile = profile_for_tables({"Sensor-28": [(2, text)]})
                request = protocol_request(address=0x23, adaptation="direct_only")
                result = documented_protocol(request, "", profile, {})
                self.assertEqual(result.verdict, "incompatible")
                self.assertIn("0x24, 0x25, 0x26, 0x27", result.checks[0].detail)
                self.assertIsNone(documented_protocol(protocol_request(address=0x24, adaptation="direct_only"),
                                                      "", profile, {}))
        incomplete = profile_for_tables({"Sensor-28": [(2, "Example: use 0x24 as the default address.")]})
        self.assertIsNone(documented_protocol(request, "", incomplete, {}))

    def test_complete_address_set_keeps_selector_context(self):
        """Вказує, за що відповідає контакт, без припущення про невідомі рівні."""
        profile = profile_for_tables({"Sensor-28": [(2, "The 7-bit device address is 010011x. The 6 MSB bits are fixed. "
                                                       "The least significant bit is controlled by ADR.") ]})
        result = documented_protocol(protocol_request(address=0x23, adaptation="direct_only"), "", profile, {})
        self.assertIn("0x26, 0x27", result.checks[0].detail)
        self.assertIn("рівень ADR", result.checks[0].detail)

    def test_dual_mode_does_not_confuse_ordinary_addressing(self):
        """Подвійний режим на 7 біт блокує вимогу двох 10-бітних адрес."""
        profile = profile_for_tables({
            "Ctrl-41": [(1, "I2C controller supports 7-bit and 10-bit addressing mode.")],
            "Sensor-28": [(1, "Supports 7/10-bit addressing and 7-bit dual target addressing.")],
        })
        request = protocol_request()
        question = "Потрібні дві одночасні 10-бітні адреси в одному відповідачі."
        evidence = {}
        self.assertEqual(documented_protocol(request, question, profile, evidence).verdict, "incompatible")
        self.assertEqual(set(evidence), {"Ctrl-41-0", "Sensor-28-0"})
        self.assertIsNone(documented_protocol(request, "Потрібна одна 10-бітна адреса.", profile, {}))
        profile.chunks[-1].text += " The new mode additionally supports 10-bit dual addressing."
        self.assertIsNone(documented_protocol(request, question, profile, {}))

    def test_interface_strap_needs_power_cycle_and_known_bus(self):
        """Зміна рівня дає умовний вердикт, якщо решта шини й адреса підтверджені."""
        profile = profile_for_tables({"Sensor-28": [
            (1, "If MODE is tied to VDD, I2C mode is selected. If MODE is tied to GND, SPI mode is selected."),
            (2, "MODE must be held at VDD during power-on-reset."),
            (3, "Tying ID to HIGH selects the target address 0x3D."),
        ]})
        request = protocol_request(speed_khz=200)
        wiring = "MODE на GND, ID на HIGH. Можна змінити проводку й перезапустити живлення."
        confirmed = " Рівні, частоту 200 кГц і підтягування вже перевірено."
        result = documented_protocol(request, wiring + confirmed, profile, {})
        self.assertEqual(result.verdict, "compatible_with_conditions")
        self.assertIn("0x3D", result.checks[1].detail)
        self.assertEqual(documented_protocol(request, wiring, profile, {}).verdict, "insufficient_data")
        self.assertIsNone(documented_protocol(request, "MODE на GND. ID на HIGH." + confirmed, profile, {}))
