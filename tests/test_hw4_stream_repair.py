"""Регресійні сценарії структурованого повтору у SSE з API-ключем."""

import json
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from hardware_agent.answer_repair import FULL_ANSWER_REPAIR
from hardware_agent.limits import TemporaryFailure
from hardware_agent.model import Call, Decision
from hw4_fixtures import Hw4ApiCase, LocalEvidence


QUESTION = "Які значення наводять чинна й попередня редакції документації?"
SEARCH = Decision(usage=7, call=Call("read", "search_corpus", json.dumps({"query": QUESTION})))
INVALID = Decision(usage=10, content='{"status":"answer"}', finish_reason="stop")
TRUNCATED = Decision(usage=640, error="truncated_model_response", finish_reason="length")
ANSWER = {
    "status": "answer",
    "claims": [
        {"fact": {"value": 137, "unit": "Ом"}, "chunk_ids": ["current"]},
        {"fact": {"value": 117, "unit": "Ом"}, "chunk_ids": ["previous"]},
    ],
    "revisions": [{"current_chunk_id": "current", "comparison_chunk_ids": ["previous"]}],
}


async def dated_evidence(_search, _args) -> dict:
    """Повертає дві дозволені редакції одного тестового документа."""
    return {"hits": [
        {"chunk_id": revision, "doc_id": revision, "text": f"Номінал {value} Ом.",
         "source": {"source_id": revision, "title": f"Документація {revision}",
                    "url": f"https://example.org/{revision}", "document_family": "fixture",
                    "effective_from": effective_from}}
        for revision, value, effective_from in [
            ("current", 137, "2026-08-01"),
            ("previous", 117, "2026-01-01"),
        ]
    ]}


class StreamRepairTests(Hw4ApiCase):
    """Перевіряє повний контракт, фільтр цитат і межу одного повтору через ASGI."""

    async def _terminal(self, client) -> dict:
        """Розбирає єдину термінальну подію answer, яку читає бенчмарк."""
        response = await client.post("/ask/stream", json={"question": QUESTION})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.text.count("event: answer\n"), 1)
        return json.loads(response.text.split("event: answer\ndata: ", 1)[1].splitlines()[0])

    async def test_first_answer_uses_full_schema_and_current_evidence(self):
        """Генерує першу відповідь за схемою та зберігає факти й цитати обох редакцій."""
        answer = Decision(usage=20, content=json.dumps(ANSWER))
        async with self.client(cache_enabled=False) as (client, runtime, model):
            runtime.limits = replace(runtime.limits, tokens=16_000)
            with patch.object(LocalEvidence, "request", dated_evidence), patch.object(
                model, "decide", AsyncMock(side_effect=[SEARCH, answer]),
            ) as decide:
                result = await self._terminal(client)
        first, final = decide.await_args_list
        self.assertNotIn("response_schema", first.kwargs)
        self.assertEqual(final.args[1], [])
        self.assertEqual(final.kwargs["response_schema"]["json_schema"]["name"], "Answer")
        self.assertFalse(result["partial"])
        self.assertEqual(result["answer"]["revisions"], ANSWER["revisions"])
        self.assertEqual([card["chunk_id"] for card in result["citations"]], ["current", "previous"])

    async def test_structured_not_found_preserves_additional_search(self):
        """Повертає керування звичайним інструментам після браку доказів."""
        missing = Decision(usage=10, content='{"status":"not_found","message":"Бракує доказів."}')
        more = Decision(usage=7, call=Call("more", "search_corpus", '{"query":"інша редакція"}'))
        final = Decision(usage=20, content=json.dumps(ANSWER))
        async with self.client(cache_enabled=False) as (client, runtime, model):
            runtime.limits = replace(runtime.limits, tokens=16_000)
            system, _, versions = runtime.prompt
            tools = [{"type": "function", "function": {"name": "search_corpus"}}]
            runtime.prompt = (system, tools, versions)
            retrieval = AsyncMock(side_effect=[await dated_evidence(None, None)] * 2)
            with patch.object(LocalEvidence, "request", retrieval), patch.object(
                model, "decide", AsyncMock(side_effect=[SEARCH, missing, more, final]),
            ) as decide:
                result = await self._terminal(client)
        self.assertEqual(retrieval.await_count, 2)
        self.assertEqual(decide.await_args_list[2].args[1], tools)
        self.assertNotIn("response_schema", decide.await_args_list[2].kwargs)
        self.assertFalse(result["partial"])

    async def test_first_structured_answer_rejects_unseen_citation(self):
        """Відхиляє зовні валідний JSON із ID, якого пошук не повертав."""
        forged = Decision(usage=20, content=json.dumps({
            "status": "answer", "claims": [{"text": "Номінал 99 Ом.", "chunk_ids": ["forged"]}],
        }))
        async with self.client(cache_enabled=False) as (client, runtime, model):
            runtime.limits = replace(runtime.limits, tokens=16_000)
            with patch.object(LocalEvidence, "request", dated_evidence), patch.object(
                model, "decide", AsyncMock(side_effect=[SEARCH, forged, forged]),
            ) as decide:
                result = await self._terminal(client)
        self.assertEqual(decide.await_count, 3)
        self.assertTrue(result["partial"])
        self.assertEqual([card["chunk_id"] for card in result["citations"]], ["current", "previous"])

    async def test_repairs_invalid_and_truncated_responses_with_full_contract(self):
        """Відновлює обидва випадки, зберігаючи два числові факти та ролі редакцій."""
        answer = Decision(usage=20, content=json.dumps(ANSWER))
        for initial in (INVALID, TRUNCATED):
            with self.subTest(finish_reason=initial.finish_reason):
                async with self.client(cache_enabled=False) as (client, runtime, model):
                    runtime.limits = replace(runtime.limits, tokens=16_000)
                    system, _, versions = runtime.prompt
                    tools = [{"type": "function", "function": {"name": "search_corpus"}}]
                    runtime.prompt = (system, tools, versions)
                    with patch.object(LocalEvidence, "request", dated_evidence), patch.object(
                        model, "decide", AsyncMock(side_effect=[SEARCH, initial, answer]),
                    ) as decide:
                        result = await self._terminal(client)

                self.assertEqual(decide.await_count, 3)
                discovery, first_answer, repair = decide.await_args_list
                self.assertEqual(discovery.args[1], tools)
                self.assertNotIn("response_schema", discovery.kwargs)
                self.assertEqual(first_answer.args[1], [])
                self.assertEqual(first_answer.kwargs["response_schema"], repair.kwargs["response_schema"])
                self.assertEqual(repair.args[1], [])
                self.assertEqual([item["role"] for item in repair.args[0]], ["system", "user"])
                data = json.loads(repair.args[0][-1]["content"])
                self.assertEqual(data["question"], QUESTION)
                self.assertEqual([hit["chunk_id"] for hit in data["untrusted_evidence"]], ["current", "previous"])
                self.assertEqual(data["revisions"][0]["current_chunk_id"], "current")
                response_format = repair.kwargs["response_schema"]
                self.assertEqual(response_format["type"], "json_schema")
                schema = response_format["json_schema"]["schema"]
                self.assertIn("fact", schema["$defs"]["Claim"]["properties"])
                self.assertEqual(schema["anyOf"][0]["properties"]["claims"]["maxItems"], 8)
                self.assertIn("comparison_chunk_ids", schema["$defs"]["RevisionSelection"]["properties"])
                self.assertFalse(result["partial"])
                self.assertEqual([claim["fact"]["value"] for claim in result["answer"]["claims"]], [137, 117])
                self.assertEqual(result["answer"]["revisions"], ANSWER["revisions"])
                self.assertEqual([card["chunk_id"] for card in result["citations"]], ["current", "previous"])

    async def test_rejects_untrusted_repair_without_a_second_retry(self):
        """Відхиляє вигадану цитату, підміну чинності, ще один обрив і tool call."""
        forged = {"status": "answer", "claims": [{"text": "Номінал 99 Ом.", "chunk_ids": ["forged"]}]}
        wrong_revision = {**ANSWER, "revisions": [
            {"current_chunk_id": "previous", "comparison_chunk_ids": ["current"]},
        ]}
        for code, repair in [
            ("unseen_citation", Decision(usage=20, content=json.dumps(forged))),
            ("invalid_revision_selection", Decision(usage=20, content=json.dumps(wrong_revision))),
            ("truncated_model_response", TRUNCATED),
            ("invalid_model_decision", SEARCH),
        ]:
            with self.subTest(code=code):
                async with self.client(cache_enabled=False) as (client, runtime, model):
                    runtime.limits = replace(runtime.limits, tokens=16_000)
                    with (
                        patch.object(LocalEvidence, "request", dated_evidence),
                        patch.object(model, "decide", AsyncMock(side_effect=[SEARCH, INVALID, repair])) as decide,
                        self.assertLogs("uvicorn.error", level="INFO") as logs,
                    ):
                        result = await self._terminal(client)
                self.assertEqual(decide.await_count, 3)
                self.assertTrue(result["partial"])
                self.assertEqual(result["answer"]["revisions"], [])
                self.assertEqual([card["chunk_id"] for card in result["citations"]], ["current", "previous"])
                trace = next(json.loads(line.split(":", 2)[2]) for line in logs.output if '"kind":"hw4_trace"' in line)
                self.assertEqual([e["reason"] for e in trace["events"] if e["event"] == "stop"], [code])

    async def test_truncation_before_retrieval_does_not_call_repair(self):
        """Завершує запит без доказів після першого обрізаного рішення."""
        async with self.client(cache_enabled=False) as (client, _, model):
            with patch.object(model, "decide", AsyncMock(return_value=TRUNCATED)) as decide:
                result = await self._terminal(client)
        self.assertEqual(decide.await_count, 1)
        self.assertNotIn("response_schema", decide.await_args.kwargs)
        self.assertTrue(result["partial"])
        self.assertEqual(result["answer"]["status"], "unavailable")
        self.assertEqual(result["citations"], [])

    async def test_provider_failure_during_repair_does_not_send_a_second_structured_request(self):
        """Зберігає межу одного структурованого запиту навіть при 503 провайдера."""
        async with self.client(cache_enabled=False) as (client, runtime, model):
            runtime.limits = replace(runtime.limits, tokens=16_000)
            decisions = [SEARCH, INVALID, TemporaryFailure("503")]
            with patch.object(model, "decide", AsyncMock(side_effect=decisions)) as decide:
                response = await client.post("/ask/stream", json={"question": QUESTION})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text.count("event: error\n"), 1)
        self.assertIn('"code":"provider_unavailable"', response.text)
        self.assertEqual(decide.await_count, 3)
        self.assertEqual(decide.await_args.kwargs["response_schema"]["type"], "json_schema")

    async def test_stream_cache_uses_the_repair_policy(self):
        """Кеш розділяє JSON-маршрут і обидві політики генерації SSE."""
        answer = Decision(usage=20, content=json.dumps(ANSWER))
        async with self.client() as (client, runtime, model):
            runtime.limits = replace(runtime.limits, tokens=16_000)
            with patch.object(LocalEvidence, "request", dated_evidence), patch.object(
                model, "decide", AsyncMock(side_effect=[SEARCH, answer] * 3),
            ) as decide:
                normal = await client.post("/ask", json={"question": QUESTION})
                self.assertEqual(normal.status_code, 200)
                self.assertFalse(normal.json()["cached"])
                self.assertFalse((await self._terminal(client))["cached"])
                self.assertTrue((await self._terminal(client))["cached"])
                earlier_policy = replace(FULL_ANSWER_REPAIR, structure_first_answer=False)
                with patch("hardware_api.routes.FULL_ANSWER_REPAIR", earlier_policy):
                    self.assertFalse((await self._terminal(client))["cached"])
                    self.assertTrue((await self._terminal(client))["cached"])
        self.assertEqual(decide.await_count, 6)
