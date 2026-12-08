"""Адаптер локального Chat Completions із нативними tool calls."""

import json
from dataclasses import dataclass, replace
from time import monotonic

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, DefaultAsyncHttpxClient
from pydantic import ValidationError

from hardware_agent.limits import ContractFailure, TemporaryFailure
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


class LocalModel:
    """Виконує одну асинхронну спробу Ollama з вимкненим SDK retry."""

    def __init__(self, model: str, port: int, *, host: str = "127.0.0.1", streaming: bool = False):
        """Підключається до довіреної адреси Ollama та опційно збирає потік."""
        self.name = model
        self.streaming = streaming
        self.client = AsyncOpenAI(base_url=f"http://{host}:{port}/v1", api_key="ollama", max_retries=0,
                                  http_client=DefaultAsyncHttpxClient(trust_env=False))

    async def close(self) -> None:
        """Закриває HTTP-з'єднання адаптера."""
        await self.client.close()

    async def decide(self, messages: list[dict], tools: list[dict], timeout: float, max_tokens: int) -> Decision:
        """Розрізняє придатне рішення, порожню відповідь і обрив провайдера."""
        request = dict(model=self.name, messages=messages, tools=tools,
                       temperature=0, max_tokens=max_tokens, reasoning_effort="none", timeout=timeout)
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
        except ValidationError:
            raise ContractFailure("model_protocol_error") from None
        return replace(self._decision(response), ttft_ms=ttft,
                       input_tokens=getattr(response.usage, "prompt_tokens", None),
                       output_tokens=getattr(response.usage, "completion_tokens", None))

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


def input_bound(messages: list[dict], tools: list[dict]) -> int:
    """Бере UTF-8 розмір видимого JSON і запас на шаблон Ollama.

    Для Qwen byte fallback кожен байт може коштувати токен. Запас покриває
    обгортку chat template, а фактичний usage уточнює залишок бюджету.
    """
    payload = json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False, separators=(",", ":"))
    return len(payload.encode("utf-8")) + 256 + 64 * len(messages)
