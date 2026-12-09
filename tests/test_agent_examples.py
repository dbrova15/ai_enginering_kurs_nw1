"""Регресії відтворення названих схем I²C за локальними доказами."""

import unittest
from types import SimpleNamespace

from hardware_agent.compatibility.contracts import Device, Request, render
from hardware_agent.compatibility.examples import adapter_supply_checks, check_documented_example
from hardware_agent.tools.contracts import SourceCard


def article_profile(title: str, texts: dict):
    """Створює дозволену статтю з окремими уривками таблиці та коду."""
    card = SourceCard(source_id="Example", title=title, url="https://example.test/wiring")
    alias = SimpleNamespace(source_id=card.source_id)
    chunks = [SimpleNamespace(chunk_id=key, text=value, document_id="guide", aliases=[alias])
              for key, value in texts.items()]
    return SimpleNamespace(cards={card.source_id: card}, chunks=chunks, mask=str)


class DocumentedExamplesTests(unittest.TestCase):
    """Звіряє умови прямого підключення та перестановки проводів."""

    def test_pin_table_and_fixed_code(self):
        """Об'єднує таблицю та код, розпізнає перестановку й відхиляє іншу частоту або I²C-шину."""
        profile = article_profile(r"Монтаж Atlas Pico \(демо\)", {
            "table": "Підключення I2C.\nAtlas Pico | Sensor A42\n3 (SDA) | SDA\n4 (SCL) | SCL\n"
                     "8 (3,3V) | VCC\n9 ... (GND) | GND",
            "code": "sda = machine.Pin(2)\nscl = machine.Pin(3)\nfreq = 200000\n"
                    "i2c = machine.I2C(1, sda=sda, scl=scl, freq=freq)",
        })
        request = Request(interface="i2c", controller=Device(name="Atlas Pico"), target=Device(name="Sensor A42"),
                          speed_khz=200)
        question = "Відтворюю I²C1 зі статті «Монтаж Atlas Pico (демо)» на 200 кГц."
        crossed = question + (" Зараз контакт 3 під'єднано до SCL, а контакт 4 — до SDA."
                              " Якщо можна поміняти два сигнальні дроти, як саме?")
        for wording, verdict in ((question, "compatible_direct"), (crossed, "compatible_with_conditions")):
            with self.subTest(verdict=verdict):
                evidence = {}
                result = check_documented_example(request, wording, profile, evidence)
                self.assertEqual(result.verdict, verdict)
                self.assertEqual(set(evidence), {"table", "code"})
                rendered = "\n".join(render(result, evidence, str))
                self.assertIn("контакт 3 (GP2) → SDA", rendered)
                self.assertIn("контакт 4 (GP3) → SCL", rendered)
        self.assertIsNone(check_documented_example(request, question.replace("I²C1", "I²C0"), profile, {}))
        self.assertIsNone(check_documented_example(request.model_copy(update={"speed_khz": 100}), question, profile, {}))
        self.assertIsNone(check_documented_example(request, crossed.replace("можна", "не можна"), profile, {}))

    def test_adapter_example_rejects_other_builds(self):
        """Підтверджує точну збірку з адаптером і відхиляє зміну плати, живлення чи комплектації."""
        profile = article_profile("Годинник з дисплеєм: складання", {
            "wires": "Atlas Uno і LCD 42A з I2C адаптером.\nLCD:GND - GND\nLCD:VCC - 5V\n"
                     "LCD:SDA - A4\nLCD:SCL - A5\nДругий модуль:GND - GND",
        })
        request = Request(interface="i2c", controller=Device(name="Atlas Uno"), target=Device(name="LCD 42A"))
        question = "У конфігурації з матеріалу «Годинник з дисплеєм» живлення 5 В."
        evidence = {}
        result = check_documented_example(request, question, profile, evidence)
        self.assertEqual(result.verdict, "compatible_direct")
        self.assertEqual(set(evidence), {"wires"})
        self.assertIn("A4 → SDA, A5 → SCL. 5 В → VCC", result.checks[0].detail)
        for req, text in ((request.model_copy(update={"controller": Device(name="Atlas Duo")}), question),
                          (request, question.replace("5 В", "3,3 В")),
                          (request, question + " Підключаю без I2C-адаптера.")):
            with self.subTest(question=text, board=req.controller.name):
                self.assertIsNone(check_documented_example(req, text, profile, {}))

    def test_supply_difference_keeps_the_example_as_evidence(self):
        """Цитує 5 В зі схеми й залишає пороги іншого режиму відкритими."""
        profile = article_profile("Годинник з дисплеєм: складання", {
            "wires": "Atlas UNO і LCD 42A з I2C адаптером.\nПін модуля - Пін Atlas UNO\n"
                     "LCD:GND - GND\nLCD:VCC - 5V\nLCD:SDA - A4\nLCD:SCL - A5",
        })
        request = Request(interface="i2c", controller=Device(name="Atlas Duo"), target=Device(name="LCD 42A"))
        question = "Відтворюю модуль з матеріалу «Годинник з дисплеєм». Подам 3,3 В на VCC."
        evidence = {}
        checks = adapter_supply_checks(request, question, profile, evidence)
        self.assertEqual([check.outcome for check in checks], ["pass", "unknown"])
        self.assertIn("Atlas UNO", checks[0].detail)
        self.assertIn("5 В", checks[0].detail)
        self.assertIn("логічні пороги SDA/SCL", checks[1].detail)
        self.assertIn("3.3 В", checks[1].detail)
        self.assertEqual([check.chunk_ids for check in checks], [("wires",), ("wires",)])
        self.assertEqual(set(evidence), {"wires"})
        self.assertEqual(adapter_supply_checks(request, question.replace("3,3 В", "5 В"), profile, {}), [])
