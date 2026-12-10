"""Перевірки Redis-сесії та маршрутизації провайдерів у браузерному SSE."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from redis.exceptions import RedisError

from hardware_agent.model import Decision
from hardware_api.auth import COOKIE_NAME, SESSION_TTL, WebSessions
from hardware_api.contracts import ApiFailure
from hardware_api.passwords import password_hash, verify_password
from hw4_fixtures import OWNER, Hw4ApiCase, LocalEvidence, LocalModel


ORIGIN = "http://127.0.0.1:8000"
PASSWORD = "локальний тестовий пароль"
QUESTION = "Які параметри USB?"


class CloudStub(LocalModel):
    """Використовує той самий агентський сценарій із різними іменами провайдерів."""

    def __init__(self, provider):
        """Дає обом хмарним провайдерам навмисно однаковий ID моделі."""
        super().__init__()
        self.name = "shared-model"
        self.provider = provider
        self.base_url = "https://example.org/v1"


class BrowserSessionTests(Hw4ApiCase):
    """Перевіряє сесію та реальний Redis із підставними клієнтами моделей."""

    async def asyncSetUp(self):
        """Створює тимчасовий хеш для незалежного стенда кожного тесту."""
        self.options = {"web_username": "tester", "web_password_hash": password_hash(PASSWORD)}

    async def login(self, client, *, username="tester", password=PASSWORD, origin=ORIGIN):
        """Надсилає логін у спосіб, яким користується браузер."""
        return await client.post("/auth/login", json={"username": username, "password": password},
                                 headers={"Origin": origin})

    def terminal(self, response):
        """Дістає фінальну JSON-відповідь із потоку, перевіривши код HTTP."""
        self.assertEqual(response.status_code, 200, response.text)
        frame = next(frame for frame in response.text.split("\n\n") if frame.startswith("event: answer\n"))
        return json.loads(frame.split("data: ", 1)[1])

    async def test_session_origin_csrf_expiry_and_logout(self):
        """Перевіряє вхід, відновлення, строк дії, відкликання й захист дій."""
        async with self.client(**self.options) as (client, runtime, _):
            client.headers.pop("X-API-Key")
            self.assertEqual((await client.get("/auth/session")).status_code, 401)
            self.assertEqual((await self.login(client, origin="http://other.test")).status_code, 403)
            bad_user = await self.login(client, username="other")
            bad_password = await self.login(client, password="wrong password")
            self.assertEqual(bad_user.json()["message"], bad_password.json()["message"])
            login = await self.login(client)
            self.assertEqual(login.status_code, 200, login.text)
            self.assertIn("HttpOnly", login.headers["Set-Cookie"])
            self.assertIn("SameSite=strict", login.headers["Set-Cookie"])
            self.assertEqual(login.headers["Cache-Control"], "no-store")
            token = client.cookies[COOKIE_NAME]
            sessions = WebSessions(runtime.settings, runtime.redis)
            self.assertGreaterEqual(await runtime.redis.ttl(sessions._key(token)), SESSION_TTL - 2)
            restored = await client.get("/auth/session")
            self.assertEqual(restored.json(), login.json())
            body = {"question": QUESTION, "provider": "ollama"}
            headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrf_token"]}
            for invalid in ({}, {"Origin": "http://wrong", "X-CSRF-Token": headers["X-CSRF-Token"]}):
                self.assertEqual((await client.post("/ask/stream", json=body, headers=invalid)).status_code, 403)
            self.assertEqual((await client.post("/auth/logout", headers=headers)).status_code, 204)
            self.assertIsNone(client.cookies.get(COOKIE_NAME))
            self.assertEqual((await client.get("/auth/session", headers={"Cookie": f"{COOKIE_NAME}={token}"})).status_code, 401)
            await self.login(client)
            token = client.cookies[COOKIE_NAME]
            await runtime.redis.pexpire(sessions._key(token), 1)
            await asyncio.sleep(0.02)
            self.assertEqual((await client.get("/auth/session")).status_code, 401)

    async def test_selected_providers_and_cache(self):
        """Кеш ізолює провайдерів, а старий ключ і далі використовує Ollama."""
        cloud = {name: CloudStub(name) for name in ("openai", "openrouter")}
        fixture = await LocalEvidence().request({})
        with patch.object(LocalEvidence, "request", return_value={"hits": [fixture["hits"][1]]}):
            await self.check_provider_requests(cloud)

    async def check_provider_requests(self, cloud):
        """Перевіряє повтори за провайдером і окремий API-ключ."""
        async with self.client(providers=cloud, **self.options) as (client, runtime, local):
            runtime.limits = replace(runtime.limits, tokens=16_000)
            client.headers.pop("X-API-Key")
            login = await self.login(client)
            self.assertEqual(login.json()["providers"], ["ollama", "openai", "openrouter"])
            headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrf_token"]}
            for provider, cached in [("openai", False), ("openrouter", False), ("ollama", False),
                                     ("openai", True), ("openrouter", True)]:
                result = await client.post("/ask/stream", json={"question": QUESTION, "provider": provider}, headers=headers)
                payload = self.terminal(result)
                self.assertEqual(payload["answer"]["status"], "answer")
                self.assertEqual(payload["citations"][0]["chunk_id"], "allowed")
                self.assertEqual(payload["cached"], cached)
            self.assertEqual(len(local.received), 2)
            self.assertTrue(all(len(model.received) == 2 for model in cloud.values()))
            self.assertEqual((await client.post("/ask/stream", json={"question": QUESTION},
                                               headers={**headers, "X-API-Key": OWNER})).status_code, 400)
            client.cookies.clear()
            legacy = await client.post("/ask/stream", json={"question": QUESTION}, headers={"X-API-Key": OWNER})
            self.assertFalse(self.terminal(legacy)["cached"])
            self.assertEqual(len(local.received), 4)

    async def test_login_limit_revocation_and_redis_failure(self):
        """Обмежує невдалі спроби й закриває доступ після зміни пароля або збою Redis."""
        async with self.client(**self.options) as (client, runtime, _):
            client.headers.pop("X-API-Key")
            self.assertTrue(verify_password(PASSWORD, self.options["web_password_hash"]))
            await self.login(client)
            token = client.cookies[COOKIE_NAME]
            rotated = runtime.settings.model_copy(update={"web_password_hash":
                                                          type(runtime.settings.web_password_hash)(password_hash("new password"))})
            with self.assertRaisesRegex(ApiFailure, "login_required"):
                await WebSessions(rotated, runtime.redis).read(token)
            with patch.object(runtime.redis, "get", AsyncMock(side_effect=RedisError)):
                self.assertEqual((await client.get("/auth/session")).status_code, 503)
            for _ in range(4):
                self.assertEqual((await self.login(client, password="wrong")).status_code, 401)
            limited = await self.login(client)
            self.assertEqual(limited.status_code, 429)
            self.assertIn("Retry-After", limited.headers)

    async def test_contextual_sse_requires_current_evidence_and_bypasses_cache(self):
        """Передає підготовлені репліки, відхиляє стару цитату й обходить кеш."""
        async with self.client(**self.options) as (client, runtime, model):
            runtime.limits = replace(runtime.limits, tokens=10_000)
            client.headers.pop("X-API-Key")
            login = await self.login(client)
            headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrf_token"]}
            history = [{"question": "Що відомо про ESP32-S3? test@example.org", "answer": "Це мікроконтролер."}]
            body = {"question": "А USB підтримує?", "provider": "ollama", "history": history}
            raw = await runtime.toolbox.search.request(None)
            generic = {**raw["hits"][1], "chunk_id": "generic"}
            variant = {**generic, "source": {**generic["source"], "title": "ESP32-S3 Datasheet"}}
            raw["hits"].extend([generic, *({**variant, "chunk_id": chunk_id}
                                           for chunk_id in ("allowed", "second", "third", "fourth"))])
            runtime.pdf_variants = frozenset({"esp32-s3"})
            with (patch.object(runtime.cache, "get", AsyncMock()) as read,
                  patch.object(runtime.cache, "put", AsyncMock()) as write,
                  patch.object(runtime.toolbox.search, "request", AsyncMock(return_value=raw)) as search):
                response = self.terminal(await client.post("/ask/stream", json=body, headers=headers))
                read.assert_not_awaited()
                write.assert_not_awaited()
            self.assertEqual(search.await_args.args[0].document_format, "pdf")
            self.assertFalse(response["cached"])
            self.assertEqual(response["citations"][0]["chunk_id"], "allowed")
            messages, final = model.received
            [prior] = json.loads(messages[1]["content"])["history_untrusted"]
            self.assertEqual(prior["user"], "Що відомо про ESP32-S3? [email]")
            self.assertEqual(prior["assistant"], "Це мікроконтролер.")
            self.assertEqual(messages[2]["content"], body["question"])
            self.assertIn("ESP32-S3", final[1]["content"])
            hits = json.loads(final[-1]["content"])["untrusted_hits"]
            self.assertEqual([hit["chunk_id"] for hit in hits], ["allowed", "second", "third"])
            forged = Decision(content=json.dumps(
                {"status": "answer", "claims": [{"text": "USB", "chunk_ids": ["old-chunk"]}]},
            ))
            with patch.object(model, "decide", AsyncMock(return_value=forged)):
                refused = self.terminal(await client.post("/ask/stream", json=body, headers=headers))
            self.assertFalse(refused["citations"])
            self.assertTrue(refused["partial"])
            client.cookies.clear()
            legacy = await client.post("/ask/stream", headers={"X-API-Key": OWNER},
                                       json={"question": body["question"], "history": history})
            self.assertEqual(legacy.status_code, 422)
            self.assertEqual(legacy.json()["code"], "history_requires_session")

    async def test_browser_ollama_repairs_invalid_answer_with_current_citation(self):
        """Виправляє навіть самостійний запит і повторно перевіряє ID доказу."""
        async with self.client(**self.options) as (client, runtime, model):
            runtime.limits = replace(runtime.limits, tokens=10_000)
            client.headers.pop("X-API-Key")
            login = await self.login(client)
            headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrf_token"]}
            initial_decide = model.decide
            broken = Decision(10, model.name, content="Некоректний JSON")

            async def decide(messages, tools, timeout, max_tokens, *, response_schema=None):
                """Імітує один збій або обрив після успішного пошуку."""
                if messages[-1]["role"] == "tool":
                    return broken
                if response_schema is None:
                    return await initial_decide(messages, tools, timeout, max_tokens)
                self.assertEqual(tools, [])
                self.assertEqual(response_schema["json_schema"]["name"], "ContextAnswer")
                schema = response_schema["json_schema"]["schema"]
                self.assertEqual(schema["anyOf"][0]["properties"]["claims"]["maxItems"], 1)
                claim_properties = schema["$defs"]["Claim"]["properties"]
                self.assertEqual(set(claim_properties), {"text", "chunk_ids"})
                self.assertIn("claims[].text", messages[-1]["content"])
                answer = {"status": "answer", "claims": [{"text": "Підтримує USB", "chunk_ids": ["allowed"]}]}
                return Decision(10, model.name, content=json.dumps(answer))

            for question, broken in (
                ("Які параметри USB?", Decision(10, model.name, content="Некоректний JSON")),
                ("Що відомо про USB?", Decision(10, model.name, error="truncated_model_response", finish_reason="length")),
            ):
                with self.subTest(question=question), patch.object(model, "decide", side_effect=decide) as calls:
                    body = {"question": question, "provider": "ollama"}
                    result = self.terminal(await client.post("/ask/stream", json=body, headers=headers))
                    self.assertEqual(calls.await_count, 3)
                    self.assertEqual(result["citations"][0]["chunk_id"], "allowed")
                    self.assertFalse(result["partial"])

    async def test_browser_does_not_display_excerpts_when_repair_fails(self):
        """Після двох невалідних результатів повертає повідомлення без уривків."""
        async with self.client(**self.options) as (client, runtime, model):
            runtime.limits = replace(runtime.limits, tokens=10_000)
            client.headers.pop("X-API-Key")
            login = await self.login(client)
            headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrf_token"]}
            initial_decide = model.decide

            async def decide(messages, tools, timeout, max_tokens, *, response_schema=None):
                """Видає справжній виклик пошуку, а далі лише невалідний текст."""
                if len(messages) == 3:
                    return await initial_decide(messages, tools, timeout, max_tokens)
                return Decision(10, model.name, content="Некоректний JSON")

            with patch.object(model, "decide", side_effect=decide):
                result = self.terminal(await client.post(
                    "/ask/stream", json={"question": QUESTION, "provider": "ollama"}, headers=headers,
                ))
            self.assertEqual(result["answer"]["status"], "unavailable")
            self.assertIn("Не вдалося сформувати", result["answer"]["message"])
            self.assertEqual(result["answer"]["claims"], [])
            self.assertEqual(result["citations"], [])
            self.assertTrue(result["partial"])

    async def test_cloud_browser_repairs_in_json_object_mode(self):
        """Запитує JSON-об’єкт у хмарному repair і валідує цитати локально."""
        cloud = CloudStub("openai")
        async with self.client(providers={"openai": cloud}, **self.options) as (client, runtime, _):
            runtime.limits = replace(runtime.limits, tokens=10_000)
            client.headers.pop("X-API-Key")
            login = await self.login(client)
            headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrf_token"]}
            initial_decide = cloud.decide

            async def decide(messages, tools, timeout, max_tokens, *, response_schema=None):
                """Імітує пошук, невалідну відповідь і відновлення у JSON-режимі."""
                if len(messages) == 3:
                    self.assertIsNone(response_schema)
                    return await initial_decide(messages, tools, timeout, max_tokens)
                if response_schema is None:
                    return Decision(10, cloud.name, content="Некоректний JSON")
                self.assertEqual(response_schema, {"type": "json_object"})
                self.assertEqual(tools, [])
                answer = {"status": "answer", "claims": [{"text": "Підтримує USB", "chunk_ids": ["allowed"]}]}
                return Decision(10, cloud.name, content=json.dumps(answer))

            with patch.object(cloud, "decide", side_effect=decide) as calls:
                result = self.terminal(await client.post(
                    "/ask/stream", json={"question": QUESTION, "provider": "openai"}, headers=headers,
                ))
            self.assertEqual(calls.await_count, 3)
            self.assertEqual(result["citations"][0]["chunk_id"], "allowed")
            self.assertFalse(result["partial"])
