"""Адаптери Chat Completions із нативними tool calls."""

import asyncio
import json
from dataclasses import dataclass, replace
from time import monotonic

from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError, AsyncOpenAI, DefaultAsyncHttpxClient
from pydantic import ValidationError

from hardware_agent.limits import ContractFailure, Meter, TemporaryFailure
from hardware_agent.trace import Trace
from hardware_agent.model_stream import StreamingReply


@dataclass(frozen=True)
class Call:
    """Виклик з ID провайдера та сирими аргументами для подальшої валідації."""

    id: str
    name: str
    arguments_json: str

    def as_message(self) -> dict:
        """Відновлює форму повідомлення assistant для діалогу з інструментом."""
        return {"role": "assistant", "tool_calls": [
            {"id": self.id, "type": "function",
             "function": {"name": self.name, "arguments": self.arguments_json}}]}


@dataclass(frozen=True)
class Decision:
    """Завершальний текст, виклик або безпечний код помилки моделі."""

    usage: int | None = None
    model: str | None = None
    call: Call | None = None
    content: str | None = None
    error: str | None = None
    dropped_calls: int = 0
    finish_reason: str | None = None
    retryable: bool = False
    ttft_ms: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None


class ChatModel:
    """Виконує одну асинхронну спробу Chat Completions із вимкненим SDK retry."""

    def __init__(self, provider: str, model: str, base_url: str, api_key: str, *, streaming: bool):
        """Відкриває клієнт довіреного endpoint і фіксує його ідентичність."""
        self.provider, self.name, self.base_url = provider, model, base_url
        self.streaming = streaming
        self.client = AsyncOpenAI(base_url=base_url, api_key=api_key, max_retries=0,
                                  http_client=DefaultAsyncHttpxClient(trust_env=False))

    async def close(self) -> None:
        """Закриває HTTP-з'єднання адаптера."""
        await self.client.close()

    async def decide(self, messages: list[dict], tools: list[dict], timeout: float, max_tokens: int, *,
                     response_schema: dict | None = None) -> Decision:
        """Розрізняє придатне рішення, порожню відповідь і обрив провайдера."""
        request = self._request(messages, tools, timeout, max_tokens)
        if response_schema is not None:
            request["response_format"] = response_schema
        ttft = None
        try:
            if self.streaming:
                response, ttft = await self._stream(request)
            else:
                response = await self.client.chat.completions.create(**request)
        except APITimeoutError:
            raise TemporaryFailure("timeout") from None
        except APIStatusError as error:
            if error.status_code in (429, 503) or self.streaming and 500 <= error.status_code <= 599:
                raise TemporaryFailure(str(error.status_code)) from None
            raise ContractFailure("model_http_error") from None
        except APIConnectionError:
            if self.streaming:
                raise TemporaryFailure("model_unreachable") from None
            raise ContractFailure("model_unreachable") from None
        except (APIError, ValidationError):
            raise ContractFailure("model_protocol_error") from None
        return replace(self._decision(response), ttft_ms=ttft,
                       input_tokens=getattr(response.usage, "prompt_tokens", None),
                       output_tokens=getattr(response.usage, "completion_tokens", None))

    def _request(self, messages: list[dict], tools: list[dict], timeout: float, max_tokens: int) -> dict:
        """Збирає формат запиту з урахуванням обмежень вибраного API."""
        request = dict(model=self.name, messages=messages, temperature=0, timeout=timeout)
        if self.provider == "ollama":
            request.update(tools=tools, max_tokens=max_tokens, reasoning_effort="none")
        else:
            token_field = "max_completion_tokens" if self.provider == "openai" else "max_tokens"
            request[token_field] = max_tokens
            if tools:
                request["tools"] = tools
        return request

    async def _stream(self, request: dict):
        """Вимірює час до першого тексту чи аргументу й збирає типізовану відповідь."""
        result = StreamingReply(self.name, monotonic())
        stream = await self.client.chat.completions.create(**request, stream=True,
                                                           stream_options={"include_usage": True})
        async with stream:
            async for chunk in stream:
                result.add(chunk)
        return result.finish(), result.ttft_ms

    @staticmethod
    def _decision(response) -> Decision:
        """Перетворює повну відповідь на один нативний виклик, текст або код збою."""
        usage = response.usage.total_tokens if response.usage else None
        choice = response.choices[0] if response.choices else None
        if choice is None:
            # Цю ознаку зафіксовано в real-release. У цільовому повторі рішення відновилися.
            return Decision(usage, response.model, error="empty_model_response", retryable=usage in (None, 0))
        reason = choice.finish_reason
        if reason == "length":
            return Decision(usage, response.model, error="truncated_model_response", finish_reason=reason)
        message = choice.message
        if reason in {"tool_calls", "stop"} and message.tool_calls and not message.refusal:
            call = message.tool_calls[0]
            if call.type == "function" and call.id and len(call.id) <= 160:
                return Decision(usage, response.model, Call(call.id, call.function.name, call.function.arguments),
                                dropped_calls=len(message.tool_calls) - 1, finish_reason=reason)
        if reason == "stop" and not message.tool_calls and not message.refusal:
            if message.content and message.content.strip():
                return Decision(usage, response.model, content=message.content, finish_reason=reason)
            return Decision(usage, response.model, error="empty_model_response", finish_reason=reason)
        return Decision(usage, response.model, error="invalid_model_decision", finish_reason=reason)


class LocalModel(ChatModel):
    """Зберігає чинний спосіб підключення до локального Ollama."""

    def __init__(self, model: str, port: int, *, host: str = "127.0.0.1", streaming: bool = False):
        """Передає локальну адресу без зміни контракту клієнтів ДЗ3."""
        super().__init__("ollama", model, f"http://{host}:{port}/v1", "ollama", streaming=streaming)


def input_bound(messages: list[dict], tools: list[dict], response_schema: dict | None = None) -> int:
    """Бере UTF-8 розмір видимого JSON і запас на шаблон Ollama.

    Для Qwen byte fallback кожен байт може коштувати токен. Запас покриває
    обгортку chat template, а фактичний usage уточнює залишок бюджету.
    """
    body = {"messages": messages, "tools": tools}
    if response_schema is not None:
        body["response_format"] = response_schema
    payload = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return len(payload.encode("utf-8")) + 256 + 64 * len(messages)


async def call_model(model, messages: list[dict], tools: list[dict], meter: Meter, trace: Trace, *,
                     response_schema: dict | None = None, allow_transport_retry: bool = True) -> Decision:
    """Резервує токени та застосовує мережевий retry, якщо його дозволено."""
    retries = min(meter.limits.retries, 1) if allow_transport_retry else 0
    options = {"response_schema": response_schema} if response_schema is not None else {}
    for attempt in range(retries + 1):
        timeout = meter.step()
        reserve = meter.reserve(input_bound(messages, tools, response_schema))
        trace.emit("model_attempt", step=meter.steps, attempt=attempt + 1, reserve=reserve,
                   timeout_seconds=round(timeout, 3))
        started = monotonic()
        try:
            decision = await asyncio.wait_for(
                model.decide(messages, tools, timeout, meter.limits.output_tokens, **options), timeout)
        except asyncio.CancelledError:
            meter.settle(reserve, None)
            trace.emit("model_error", code="cancelled", usage="unknown", duration_ms=(monotonic() - started) * 1000)
            raise
        except (TimeoutError, TemporaryFailure) as error:
            meter.settle(reserve, None)
            code = "timeout" if isinstance(error, TimeoutError) else str(error)
            trace.emit("model_error", code=code, usage="unknown", duration_ms=(monotonic() - started) * 1000)
            if attempt == retries:
                raise ContractFailure("model_unavailable") from None
            await meter.pause(attempt)
        except ContractFailure as error:
            meter.settle(reserve, None)
            trace.emit("model_error", code=str(error), usage="unknown", duration_ms=(monotonic() - started) * 1000)
            raise
        else:
            meter.settle(reserve, None if decision.error and decision.usage == 0 else decision.usage)
            duration_ms = (monotonic() - started) * 1000
            if decision.error:
                trace.emit("model_error", code=decision.error, finish_reason=decision.finish_reason,
                           tokens=decision.usage, duration_ms=duration_ms, ttft_ms=decision.ttft_ms,
                           decision="retry" if decision.retryable and attempt < retries else "error")
                if decision.retryable and attempt < retries:
                    await meter.pause(attempt)
                    continue
            trace.emit("model_result", actual_model=decision.model, tokens=decision.usage,
                       decision="tool" if decision.call else "error" if decision.error else "final",
                       dropped_calls=decision.dropped_calls, finish_reason=decision.finish_reason,
                       ttft_ms=decision.ttft_ms, duration_ms=duration_ms, input_tokens=decision.input_tokens,
                       output_tokens=decision.output_tokens)
            return decision
    raise AssertionError("Цикл повторів моделі не повернув рішення")
