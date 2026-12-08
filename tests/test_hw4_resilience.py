"""Регресії обліку і завершення операцій ДЗ4 після перегляду."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

from redis.exceptions import RedisError
from starlette.requests import ClientDisconnect

from hardware_api.jobs import TRANSITION
from hardware_api.routes import ReservedStream
from hw4_fixtures import OWNER, Hw4ApiCase, LocalModel


class ResilienceTests(Hw4ApiCase):
    """Зіставляє відповіді API з фактичним станом Redis і метриками."""

    async def test_http_latency_excludes_health_and_job_execution(self):
        """Усі три види роботи мають незалежні виміри за реальними маршрутами."""
        async with self.client() as (client, _, _):
            body = {"question": "Яку напругу використовує ESP32?"}
            asked = await client.post("/ask", json=body)
            self.assertEqual(asked.status_code, 200)
            job = await client.post("/jobs", json=body)
            self.assertEqual(job.status_code, 202)
            health = await client.get("/health")
            self.assertEqual(health.status_code, 200)
            polled = await client.get(job.json()["status_url"])
            self.assertEqual(polled.json()["status"], "succeeded")
            result = (await client.get("/metrics")).json()
            self.assertEqual(result["traffic"]["requests"], 1)
            self.assertEqual(result["traffic"]["job_executions"], 1)
            self.assertEqual(result["traffic"]["service_requests"], 3)
            self.assertEqual(result["latency"]["n"], 1)
            self.assertEqual(result["latency"]["jobs"]["n"], 1)

    async def test_disconnect_while_sending_headers_refunds_unused_lease(self):
        """Збій до першої SSE-події не запускає модель і не списує бюджет."""
        async with self.client() as (_, runtime, model):
            trace = runtime.obs.trace()
            request = SimpleNamespace(state=SimpleNamespace(trace=trace))
            owner = runtime.admission.identify(OWNER)
            prepared = await runtime.prepare(owner, runtime.check("Параметри USB", trace), model, trace)
            stream = ReservedStream(request, runtime, prepared, model)

            async def broken_send(_message):
                """Відтворює транспортний збій ще при надсиланні HTTP-заголовків."""
                raise OSError("control disconnect")

            with self.assertRaises(ClientDisconnect):
                await stream({"type": "http", "asgi": {"spec_version": "2.4"}}, None, broken_send)

            self.assertEqual(model.received, [])
            self.assertEqual(int(await runtime.redis.get(prepared.lease.counter_key)), 0)
            self.assertEqual(trace.events[-1]["budget_used"], 0)

    async def test_incomplete_job_is_reconciled_after_failed_final_save(self):
        """Після тимчасової помилки Redis опитування виявляє відсутнього виконавця."""
        async with self.client() as (client, runtime, model):
            original = runtime.redis.eval

            async def unavailable_once(script, *args):
                """Збій стосується лише фінального запису успіху задачі."""
                if script == TRANSITION and json.loads(args[-1])["status"] == "succeeded":
                    raise RedisError("control outage")
                return await original(script, *args)

            with patch.object(runtime.redis, "eval", unavailable_once):
                accepted = await client.post("/jobs", json={"question": "Параметри ESP32"})

            self.assertEqual(accepted.status_code, 202)
            job_id = accepted.json()["job_id"]
            stored = json.loads(await runtime.redis.get(runtime.jobs._key(job_id)))
            self.assertEqual(stored["status"], "running")
            self.assertNotIn(job_id, runtime.jobs.pending)
            for _ in range(2):
                status = await client.get(accepted.json()["status_url"])
                self.assertEqual(status.json()["status"], "interrupted")
            self.assertEqual(len(model.received), 2)

    async def test_full_query_queue_rejects_without_spending_tokens(self):
        """Зайнятий виконавець і нульова черга дають контрольований 503."""
        entered, release = asyncio.Event(), asyncio.Event()

        class BlockedModel(LocalModel):
            """Утримує слот, поки другий запит перевіряє межу черги."""

            async def decide(self, *args):
                """Розблоковує виконання після перевірки відмови."""
                entered.set()
                await release.wait()
                return await super().decide(*args)

        async with self.client(model=BlockedModel(), max_active=1, max_waiting=0) as (client, runtime, model):
            first = asyncio.create_task(client.post("/ask", json={"question": "Параметри USB"}))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                rejected = await client.post("/ask", json={"question": "Параметри UART"})
                self.assertEqual(rejected.status_code, 503)
                self.assertEqual(rejected.json()["code"], "request_deadline")
                self.assertEqual(model.received, [])
            finally:
                release.set()
                await first
            self.assertEqual((await first).status_code, 200)
            self.assertEqual(runtime.obs.active, 0)

    async def test_waiting_query_expires_without_starting_model(self):
        """Місце в черзі не дозволяє чекати довше налаштованої межі."""
        async with self.client(max_active=1, max_waiting=1, queue_timeout_seconds=0.02) as (client, runtime, model):
            await runtime.slots.acquire()
            try:
                response = await client.post("/ask", json={"question": "Який інтерфейс має ESP32?"})
            finally:
                runtime.slots.release()
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["code"], "request_deadline")
            self.assertEqual(runtime.obs.waiting, 0)
            self.assertEqual(model.received, [])
