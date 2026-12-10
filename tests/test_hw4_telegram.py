"""Офлайн-перевірки операційного алерту й конфігурації бота."""

import json
import os
import unittest
from functools import partial
from unittest.mock import patch

import httpx
from pydantic import SecretStr

from hardware_api.config import Settings
from hardware_api.observability import Observability
from hardware_api.telegram_alerts import TelegramAlerts
from hw4_fixtures import Hw4ApiCase, LocalModel


TOKEN = "123:synthetic_bot_token"
CHAT_ID = "-100123456"


class TelegramSettingsTests(unittest.TestCase):
    """Перевіряє змінні середовища без фактичного токена."""

    def test_reads_exact_environment_variables(self):
        """Приймає TELEGRAM_API і TELEGRAM_CHAT_ID, а заповнювач ігнорує."""
        variables = {"HW4_API_KEYS": "testkey0123456789abcdefgh", "TELEGRAM_CHAT_ID": CHAT_ID}
        with patch.dict(os.environ, {**variables, "TELEGRAM_API": TOKEN}, clear=True):
            settings = Settings.from_environment()
            self.assertEqual(settings.telegram_api.get_secret_value(), TOKEN)
            self.assertEqual(settings.telegram_chat_id, CHAT_ID)
            self.assertNotIn(TOKEN, repr(settings))
        with patch.dict(os.environ, {**variables, "TELEGRAM_API": "****"}, clear=True):
            self.assertIsNone(Settings.from_environment().telegram_api)


class TelegramDeliveryTests(unittest.IsolatedAsyncioTestCase):
    """Перевіряє поріг, безпечний вміст і відмови без мережі."""

    async def test_sends_one_message_when_threshold_is_reached(self):
        """Доставляє один алерт після п’ятого збою лише з операційними полями."""
        requests = []

        async def accept(request: httpx.Request) -> httpx.Response:
            """Запам’ятовує локальний запит і повертає підтвердження Telegram."""
            requests.append(request)
            return httpx.Response(200, json={"ok": True})

        sender = TelegramAlerts(SecretStr(TOKEN), CHAT_ID, transport=httpx.MockTransport(accept))
        obs = Observability(clock=lambda: 0, notify=sender.schedule)
        with self.assertLogs("uvicorn.error", level="INFO") as logs:
            for _ in range(4):
                obs.finish(obs.trace(), "provider_unavailable")
            self.assertIsNone(sender.pending)
            trace = obs.trace()
            trace.emit("guard_mask", location="input", question="synthetic@example.org")
            obs.finish(trace, "provider_unavailable")
            obs.finish(obs.trace(), "provider_unavailable")
            await sender.close()
        self.assertEqual(len(requests), 1)
        request, = requests
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url.host, "api.telegram.org")
        self.assertEqual(request.url.path, f"/bot{TOKEN}/sendMessage")
        payload = json.loads(request.content)
        self.assertEqual(payload["chat_id"], CHAT_ID)
        self.assertEqual(set(payload), {"chat_id", "text"})
        self.assertIn("provider_unavailable", payload["text"])
        self.assertIn("300 с: 5", payload["text"])
        self.assertIn(trace.run_id, payload["text"])
        self.assertNotIn("synthetic@example.org", payload["text"])
        self.assertIn("hw4_alert_delivered", "\n".join(logs.output))
        self.assertNotIn(TOKEN, "\n".join(logs.output))

    async def test_delivery_failure_keeps_alert_and_secrets_out_of_logs(self):
        """Залишає первинний алерт при відмові HTTP, Telegram або мережі."""
        for failure in ("http", "telegram", "timeout"):
            with self.subTest(failure=failure):
                await self._check_delivery_failure(failure)

    async def _check_delivery_failure(self, failure: str) -> None:
        """Підміняє відповідь або виняток і перевіряє безпечний лог доставки."""
        async def reject(request: httpx.Request) -> httpx.Response:
            """Повертає діагностику з токеном, яку застосунок має відкинути."""
            if failure == "timeout":
                raise httpx.ReadTimeout(str(request.url), request=request)
            return httpx.Response(503 if failure == "http" else 200, json={"ok": False, "detail": TOKEN})

        sender = TelegramAlerts(SecretStr(TOKEN), CHAT_ID, transport=httpx.MockTransport(reject))
        obs = Observability(clock=lambda: 0, notify=sender.schedule)
        with self.assertLogs("uvicorn.error", level="WARNING") as logs:
            for _ in range(5):
                obs.finish(obs.trace(), "provider_unavailable")
            await sender.close()
        self.assertEqual(len(logs.output), 2)
        self.assertIn('"kind":"hw4_alert"', logs.output[0])
        self.assertIn("hw4_alert_delivery_failed", logs.output[1])
        self.assertNotIn(TOKEN, "\n".join(logs.output))


class TelegramApiTests(Hw4ApiCase):
    """Перевіряє підключення доставки в життєвому циклі API."""

    async def test_configured_api_sends_telegram_alert_for_provider_failures(self):
        """Передає підставному Telegram trace_id п’ятого невдалого запиту."""
        messages = []

        async def accept(request: httpx.Request) -> httpx.Response:
            """Зберігає службовий вміст для перевірки після завершення API."""
            messages.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})

        sender = partial(TelegramAlerts, transport=httpx.MockTransport(accept))
        options = {"model": LocalModel("503"), "telegram_api": TOKEN, "telegram_chat_id": CHAT_ID}
        with patch("hardware_api.runtime.TelegramAlerts", new=sender), self.assertLogs("uvicorn.error", level="WARNING"):
            async with self.client(**options) as (client, _, _):
                for _ in range(5):
                    response = await client.post("/ask", json={"question": "Що відомо про STM32?"})
                    self.assertEqual(response.status_code, 503)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["chat_id"], CHAT_ID)
        self.assertIn(response.headers["x-trace-id"], messages[0]["text"])
