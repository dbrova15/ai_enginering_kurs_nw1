"""Відтворює OpenAI-сумісний SSE Ollama без зовнішньої мережі."""

import json
import unittest

import httpx
from openai import AsyncOpenAI

from hardware_agent.model import ChatModel, LocalModel


class ModelStreamTests(unittest.IsolatedAsyncioTestCase):
    """Перевіряє складання аргументів, usage та TTFT для чинної схеми ДЗ3."""

    async def test_assembles_non_strict_tool(self):
        """Складає tool call із двох чанків і usage з останньої події."""
        events = [
            {"choices": [{"index": 0, "delta": {"role": "assistant"}}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "call_1", "type": "function",
                 "function": {"name": "search_corpus", "arguments": '{"query":'}},
            ]}}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": '"ESP32"}'}},
            ]}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {"total_tokens": 20, "prompt_tokens": 14, "completion_tokens": 6}},
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            """Повертає записаний формат SSE й перевіряє локальний контракт запиту."""
            self.assertTrue(json.loads(request.content)["stream"])
            base = {"id": "fixture", "created": 1, "model": "qwen3:8b", "object": "chat.completion.chunk"}
            stream = "".join(f"data: {json.dumps({**base, **event})}\n\n" for event in events)
            return httpx.Response(200, text=stream + "data: [DONE]\n\n", headers={"Content-Type": "text/event-stream"})

        model = LocalModel("qwen3:8b", 11434, streaming=True)
        await model.close()
        model.client = AsyncOpenAI(base_url="http://test/v1", api_key="fixture", max_retries=0,
                                   http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        try:
            tool = {"type": "function", "function": {"name": "search_corpus", "parameters": {"type": "object"}}}
            decision = await model.decide([{"role": "user", "content": "ESP32"}], [tool], 3, 20)
        finally:
            await model.close()
        self.assertEqual(decision.call.arguments_json, '{"query":"ESP32"}')
        self.assertEqual(decision.call.name, "search_corpus")
        self.assertEqual((decision.usage, decision.input_tokens, decision.output_tokens), (20, 14, 6))
        self.assertGreaterEqual(decision.ttft_ms, 0)

    async def test_cloud_profiles_send_provider_specific_options(self):
        """Перевіряє формат обох хмарних запитів без зовнішньої мережі."""
        for provider, endpoint, token_field in (
            ("openai", "https://api.openai.com/v1", "max_completion_tokens"),
            ("openrouter", "https://openrouter.ai/api/v1", "max_tokens"),
        ):
            with self.subTest(provider=provider):
                model = ChatModel(provider, "fixture", endpoint, "fixture-key", streaming=True)
                await model.close()

                def handler(request: httpx.Request) -> httpx.Response:
                    """Фіксує endpoint і параметри та повертає мінімальний SSE."""
                    self.assertEqual(str(request.url), endpoint + "/chat/completions")
                    self.assertEqual(request.headers["Authorization"], "Bearer fixture-key")
                    body = json.loads(request.content)
                    self.assertEqual(body[token_field], 20)
                    self.assertEqual(body["response_format"], {"type": "json_object"})
                    self.assertNotIn("reasoning_effort", body)
                    self.assertNotIn("tools", body)
                    event = {"id": "fixture", "created": 1, "model": "fixture-actual",
                             "object": "chat.completion.chunk", "choices": [
                                 {"index": 0, "delta": {"content": "{}"}, "finish_reason": "stop"}]}
                    return httpx.Response(200, text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n",
                                          headers={"Content-Type": "text/event-stream"})

                model.client = AsyncOpenAI(base_url=endpoint, api_key="fixture-key", max_retries=0,
                                           http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
                try:
                    decision = await model.decide([{"role": "user", "content": "ESP32"}], [], 3, 20,
                                                  response_schema={"type": "json_object"})
                finally:
                    await model.close()
                self.assertEqual((decision.model, decision.content), ("fixture-actual", "{}"))
