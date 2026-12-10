"""Доставка операційного алерту до обраного Telegram-чату."""

import asyncio
import logging

import httpx
from pydantic import SecretStr


DELIVERY_TIMEOUT_SECONDS = 5
logger = logging.getLogger("uvicorn.error")


class TelegramAlerts:
    """Надсилає алерт у фоні з обмеженим часом виконання."""

    def __init__(self, token: SecretStr, chat_id: str, *, transport: httpx.AsyncBaseTransport | None = None):
        """Утримує токен, отримувача та окремий транспорт на час життя API."""
        self.token = token
        self.chat_id = chat_id
        self.transport = transport if transport is not None else httpx.AsyncHTTPTransport()
        self.pending: asyncio.Task | None = None

    def schedule(self, alert: dict) -> None:
        """Запускає доставку без очікування в запиті, який спричинив алерт."""
        if self.pending is None or self.pending.done():
            self.pending = asyncio.create_task(self._send(alert))

    async def close(self) -> None:
        """Чекає завершення обмеженої за часом доставки та закриває транспорт."""
        try:
            if self.pending is not None:
                await self.pending
        finally:
            await self.transport.aclose()

    async def _send(self, alert: dict) -> None:
        """Журналює результат доставки лише за trace_id, без відповіді Telegram."""
        text = (
            f"HardwareResearch AI: {alert['code']}. "
            f"Збоїв за {alert['window_seconds']} с: {alert['failures']}.\n"
            f"Trace ID: {alert['trace_id']}\n{alert['operator_action']}"
        )
        try:
            delivered = await asyncio.wait_for(self._deliver(text), timeout=DELIVERY_TIMEOUT_SECONDS)
        except (httpx.HTTPError, ValueError, asyncio.TimeoutError):
            delivered = False
        if delivered:
            logger.info("hw4_alert_delivered trace_id=%s", alert["trace_id"])
        else:
            logger.warning("hw4_alert_delivery_failed trace_id=%s", alert["trace_id"])

    async def _deliver(self, text: str) -> bool:
        """Викликає sendMessage і перевіряє, що Telegram прийняв повідомлення."""
        request = httpx.Request(
            "POST", f"https://api.telegram.org/bot{self.token.get_secret_value()}/sendMessage",
            json={"chat_id": self.chat_id, "text": text},
        )
        # HTTPX AsyncClient журналює URL, а Telegram вимагає токен у його шляху.
        response = await self.transport.handle_async_request(request)
        try:
            if not response.is_success:
                return False
            await response.aread()
            payload = response.json()
            return isinstance(payload, dict) and payload.get("ok") is True
        finally:
            await response.aclose()
