"""Офлайн-перевірки меж та ізоляції агента HW3."""

import asyncio
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from pydantic import ValidationError

from hardware_agent.answers import Answer, check_outcome, parse_answer
from hardware_agent.cli import parser
from hardware_agent.evaluation.contracts import count_rows
from hardware_agent.evaluation.grading import has_fact
from hardware_agent.feedback import FeedbackStore, Grant
from hardware_agent.limits import ContractFailure, Limits, Meter, Stopped
from hardware_agent.loop import Agent, Turn
from hardware_agent.model import Call, Decision, LocalModel
from hardware_agent.revisions import revision_hints
from hardware_agent.session import Exchange, Session
from hardware_agent.tools.contracts import Evidence, FeedbackArgs, MetadataArgs, SearchArgs, SourceCard, load_prompts
from hardware_agent.tools.dispatch import ToolContext, Toolbox, _excerpt
from hardware_agent.trace import Trace
from hardware_rag.config import ROOT


class AgentContractTests(unittest.TestCase):
    """Перевіряє модельні межі та походження без зовнішньої мережі."""

    def test_explicit_filters_and_strict_arguments(self):
        """Невідомий фільтр, додатковий шлях і неявні типи відхиляються."""
        with self.assertRaises(ValidationError):
            SearchArgs(query="ESP32", language="klingon")
        with self.assertRaises(ValidationError):
            MetadataArgs.model_validate({"source_id": "DS-ESP32", "path": "C:/temp"})
        with self.assertRaises(ValidationError):
            FeedbackArgs(reply_id=uuid4().hex, rating="4")

    def test_versions_and_closed_schemas(self):
        """Версійний промпт та три вузькі JSON-схеми завантажуються разом."""
        _, tools, versions = load_prompts(ROOT / "prompts/hw3/v1")
        self.assertEqual(versions["version"], "v1")
        self.assertEqual({tool["function"]["name"] for tool in tools},
                         {"search_corpus", "submit_feedback", "get_source_metadata"})
        self.assertTrue(all(tool["function"]["parameters"]["additionalProperties"] is False for tool in tools))

    def test_unseen_id_and_malformed_reply(self):
        """Вигадані цитати та відповіді без оголошеного статусу відкидаються."""
        with self.assertRaisesRegex(ContractFailure, "unseen_citation"):
            parse_answer('{"status":"answer","claims":[{"text":"117 Ом","chunk_ids":["fake"]}]}', {}, str)
        with self.assertRaisesRegex(ContractFailure, "invalid_answer"):
            parse_answer('{"message":"тест"}', {}, str)

    def test_corpus_mode_rejects_uncited_direct_fact(self):
        """Факт про корпус у довільному повідомленні не проходить перевірку режиму."""
        result = Answer(status="direct", message="Номінал становить 21 Ом.")
        with self.assertRaisesRegex(ContractFailure, "corpus_evidence_required"):
            check_outcome(result, [], {}, date(2026, 5, 15), False, mode="corpus")

    def test_cli_modes(self):
        """CLI задає режими типово й дозволяє їх явно обирати."""
        cli = parser()
        self.assertEqual(cli.parse_args(["ask", "Що каже корпус?"]).mode, "corpus")
        self.assertEqual(cli.parse_args(["chat"]).mode, "dialogue")
        self.assertEqual(cli.parse_args(["ask", "--mode", "dialogue", "Привіт"]).mode, "dialogue")
        self.assertEqual(cli.parse_args(["chat", "--mode", "corpus"]).mode, "corpus")

    def test_future_citation_cannot_be_current(self):
        """Видана цитата майбутньої редакції не доводить її чинності."""
        current, future = self._hit("current", "2026-04-01"), self._hit("future", "2026-07-01")
        evidence = {item.chunk_id: item for item in (current, future)}
        reply = parse_answer('{"status":"answer","claims":[{"text":"Чинна редакція",'
                             '"chunk_ids":["future"]}]}', evidence, str)
        with self.assertRaisesRegex(ContractFailure, "revision_selection_required"):
            check_outcome(reply, [], evidence, date(2026, 5, 15), False)
        explicit = parse_answer('{"status":"answer","claims":[{"text":"Значення майбутньої редакції",'
                                '"chunk_ids":["future"]}],"revisions":[{"current_chunk_id":"future"}]}',
                                evidence, str)
        with self.assertRaisesRegex(ContractFailure, "invalid_revision_selection"):
            check_outcome(explicit, [], evidence, date(2026, 5, 15), False)

    def test_fact_checker_rejects_negation_with_valid_citation(self):
        """Збіг числа та посилання не зараховує текст із запереченням."""
        hit = self._hit("sample", "2026-04-01").model_copy(update={"text": "Номінал 137 Ом"})
        evidence = {hit.chunk_id: hit}
        reply = parse_answer('{"status":"answer","claims":[{"text":"Не 137 Ом",'
                             '"chunk_ids":["sample"]}]}', evidence, str)
        self.assertFalse(has_fact(Turn(reply, evidence, {}), "137", "Ом", "sample", "137 Ом"))

    def test_clipped_evidence_is_contiguous_and_keeps_match(self):
        """Скорочений вихід лишає точний уривок біля ключового терміна."""
        hit = self._hit("old", "2026-01-01")
        hit.text = "текст " * 300 + " Волтрикс 137 Ом " + "далі " * 300
        clipped = _excerpt(hit, "Волтрикс")
        self.assertIn("Волтрикс 137 Ом", clipped.text)
        self.assertIn(clipped.text, hit.text)
        self.assertLessEqual(len(clipped.text.encode("utf-8")), 1100)

    def test_limits_bill_failed_attempt_and_unknown_usage(self):
        """Резерв лишається витраченим, коли usage не повернувся."""
        meter = Meter(Limits(steps=1, tokens=7, output_tokens=2))
        meter.step()
        meter.settle(meter.reserve(5), None)
        self.assertEqual((meter.used_tokens, meter.usage_unknown), (7, 1))
        with self.assertRaisesRegex(Stopped, "step_limit"):
            meter.step()
        with self.assertRaisesRegex(Stopped, "token_limit"):
            meter.reserve(1)

    def test_context_memory_bound_and_isolation(self):
        """Межа прибирає повні найстаріші пари; інша сесія порожня."""
        session = Session(token_bound=280, exchange_limit=6)
        before = Exchange("1", "one", "two")
        after = Exchange("2", "three" * 5, "four")
        session.remember(before)
        session.remember(after)
        self.assertFalse(session.contains("1"))
        self.assertTrue(session.contains("2"))
        self.assertEqual(Session().context(), [])

    def test_current_revision_uses_effective_instead_of_publication(self):
        """Майбутня дата відсікається, а однакова чинність позначає суперечність."""
        old, current, future = self._hit("old", "2026-01-01"), self._hit("current", "2026-04-01"), self._hit("future", "2026-07-01")
        hint, = revision_hints([old, future, current], date(2026, 5, 15))
        self.assertEqual((hint["current_chunk_id"], hint["previous_chunk_id"]), ("current", "old"))
        ambiguous, = revision_hints([current, self._hit("other", "2026-04-01")], date(2026, 5, 15))
        self.assertEqual(ambiguous["status"], "ambiguous_or_not_effective")

    @staticmethod
    def _hit(identifier: str, effective: str) -> Evidence:
        """Повертає контрольний уривок для редакції з указаною датою."""
        card = SourceCard(source_id=identifier, title=identifier, url="https://example.test/card",
                          document_family="sample", published_at="2025-01-01", effective_from=effective)
        return Evidence(chunk_id=identifier, doc_id=identifier, text=effective, source=card)


class AgentFeedbackTests(unittest.TestCase):
    """Перевіряє незворотні дії на тимчасовій базі."""

    def test_receipt_before_write_has_no_side_effect(self):
        """Команда читання відсутньої квитанції не створює сховище."""
        with TemporaryDirectory() as folder:
            path = Path(folder) / "nested" / "feedback.sqlite3"
            self.assertIsNone(FeedbackStore(path).receipt(uuid4().hex))
            self.assertFalse(path.parent.exists())

    def test_valid_write_replay_and_session_binding(self):
        """Повтор із тим самим прив'язуванням не створює новий рядок."""
        with TemporaryDirectory() as folder:
            path = Path(folder) / "feedback.sqlite3"
            session = Session()
            args = FeedbackArgs(reply_id=uuid4().hex, correction="  Тест  ")
            grant = Grant.confirmed(session.id, args)
            store = FeedbackStore(path)
            first = store.record(grant, session.id, args, monotonic() + 5)
            repeat = store.record(grant, session.id, args, monotonic() + 5)
            self.assertTrue(first.created)
            self.assertFalse(repeat.created)
            self.assertEqual(FeedbackStore(path).receipt(grant.operation_id), repeat)
            self.assertEqual(store.context(session.id)[0]["correction"], "Тест")
            self.assertEqual(store.context(Session().id), [])
            with self.assertRaisesRegex(ContractFailure, "feedback_binding_mismatch"):
                store.record(grant, Session().id, args, monotonic() + 5)

    def test_expired_grant_cannot_create_storage(self):
        """Згода зі спливлим дедлайном не відкриває SQLite для запису."""
        with TemporaryDirectory() as folder:
            path = Path(folder) / "feedback.sqlite3"
            session = Session()
            args = FeedbackArgs(reply_id=uuid4().hex, rating=3)
            with self.assertRaisesRegex(Stopped, "deadline"):
                FeedbackStore(path).record(Grant.confirmed(session.id, args), session.id, args, monotonic() - 1)
            self.assertFalse(path.exists())


class AgentAsyncTests(unittest.IsolatedAsyncioTestCase):
    """Перевіряє нативний протокол моделі та прострочену згоду."""

    async def test_model_keeps_only_first_call_and_reports_the_rest(self):
        """Кілька пропозицій лишають один виклик для поточного кроку."""
        calls = [SimpleNamespace(type="function", id=f"call-{index}",
                                 function=SimpleNamespace(name="search_corpus", arguments='{"query":"test"}'))
                 for index in (1, 2)]
        choice = SimpleNamespace(finish_reason="tool_calls",
                                 message=SimpleNamespace(tool_calls=calls, refusal=None))
        reply = SimpleNamespace(usage=SimpleNamespace(total_tokens=20), choices=[choice], model="qwen3:8b")
        model = LocalModel("qwen3:8b", 11434)
        try:
            with patch.object(model.client.chat.completions, "create", AsyncMock(return_value=reply)):
                decision = await model.decide([], [], 2, 40)
            self.assertEqual((decision.call.id, decision.dropped_calls), ("call-1", 1))
        finally:
            await model.close()

    async def test_late_approval_is_discarded_before_issue(self):
        """Навіть згода при скасуванні не створює квитанцію після дедлайну."""
        async def finish_late(args, timeout):
            """Симулює приглушення скасування зовнішнім callback вводу."""
            try:
                await asyncio.sleep(timeout + 1)
            except asyncio.CancelledError:
                return True

        with TemporaryDirectory() as folder:
            store = FeedbackStore(Path(folder) / "feedback.sqlite3")
            session, issued = Session(), []
            reply_id = uuid4().hex
            session.remember(Exchange(reply_id, "привіт", "вітаю"))
            context = ToolContext(Meter(Limits(deadline_seconds=0.02)), Trace({}), session,
                                  date(2026, 5, 15), feedback_intent=True, feedback_reply=reply_id)
            tool = Toolbox(None, None, store, finish_late, issued.append)
            with self.assertRaisesRegex(Stopped, "deadline"):
                await tool.execute(Call("one", "submit_feedback",
                                        FeedbackArgs(reply_id=reply_id, rating=4).model_dump_json()), context)
            self.assertFalse(store.path.exists())
            self.assertEqual(issued, [])

    async def test_feedback_requires_explicit_target_and_cannot_change_it(self):
        """Відсутній або підмінений ID не запускає підтвердження чи запис."""
        with TemporaryDirectory() as folder:
            store = FeedbackStore(Path(folder) / "feedback.sqlite3")
            confirm = AsyncMock(return_value=True)
            session = Session()
            reply_id, other_id = uuid4().hex, uuid4().hex
            session.remember(Exchange(reply_id, "привіт", "вітаю"))
            session.remember(Exchange(other_id, "ще", "гаразд"))
            toolbox = Toolbox(None, None, store, confirm, lambda operation_id: None)
            fake = SimpleNamespace(name="offline", decide=AsyncMock())
            agent = Agent(fake, toolbox, ("", [], {}), {}, str)
            turn = await agent.ask("/feedback оцінка 4", session, Limits(), date(2026, 5, 15))
            self.assertEqual(turn.answer.status, "clarify")
            fake.decide.assert_not_awaited()
            context = ToolContext(Meter(Limits()), Trace({}), session, date(2026, 5, 15),
                                  feedback_intent=True, feedback_reply=reply_id)
            call = Call("one", "submit_feedback", FeedbackArgs(reply_id=other_id, rating=4).model_dump_json())
            output = await toolbox.execute(call, context)
            self.assertEqual(output.payload["status"], "invalid_arguments")
            confirm.assert_not_awaited()
            self.assertFalse(store.path.exists())
    async def test_provider_response_classification(self):
        """Адаптер розрізняє порожню відповідь і обрив за ознаками Ollama."""
        model = LocalModel("qwen3:8b", 11434)
        empty = SimpleNamespace(choices=[], usage=SimpleNamespace(total_tokens=0), model=model.name)
        truncated = SimpleNamespace(choices=[SimpleNamespace(finish_reason="length")], usage=None, model=model.name)
        try:
            with patch.object(model.client.chat.completions, "create", AsyncMock(side_effect=[empty, truncated])):
                decisions = [await model.decide([], [], 1, 32) for _ in range(2)]
        finally:
            await model.close()
        self.assertEqual([(result.error, result.retryable) for result in decisions],
                         [("empty_model_response", True), ("truncated_model_response", False)])

    async def test_model_sends_structured_format_only_when_requested(self):
        """Додає JSON Schema до цього виклику й зберігає попереднє тіло звичайного запиту."""
        model = LocalModel("qwen3:8b", 11434)
        response = SimpleNamespace(choices=[], usage=None, model=model.name)
        create = AsyncMock(return_value=response)
        schema = {"type": "json_schema", "json_schema": {"name": "Test", "schema": {"type": "object"}}}
        try:
            with patch.object(model.client.chat.completions, "create", create):
                await model.decide([], [], 1, 32)
                await model.decide([], [], 1, 32, response_schema=schema)
        finally:
            await model.close()
        self.assertNotIn("response_format", create.await_args_list[0].kwargs)
        self.assertEqual(create.await_args_list[1].kwargs["response_format"], schema)

    async def test_model_retry_after_feedback_keeps_one_write(self):
        """Повтор моделі після commit зберігає результат інструмента й одну квитанцію."""
        reply_id = uuid4().hex
        session = Session()
        session.remember(Exchange(reply_id, "Привіт", "Вітаю"))
        call = Call("feedback", "submit_feedback", f'{{"reply_id":"{reply_id}","rating":4}}')
        model = SimpleNamespace(name="scripted", decide=AsyncMock(side_effect=[
            Decision(10, call=call), Decision(0, error="empty_model_response", retryable=True),
            Decision(10, content='{"status":"direct","message":"Записано."}'),
        ]))
        with TemporaryDirectory() as folder:
            store = FeedbackStore(Path(folder) / "feedback.sqlite3")
            issued = []
            confirm = AsyncMock(return_value=True)
            toolbox = Toolbox(None, None, store, confirm, issued.append)
            agent = Agent(model, toolbox, ("", [], {}), {}, str)
            turn = await agent.ask(f"/feedback {reply_id} оцінка 4", session,
                                   Limits(backoff_seconds=0), date(2026, 5, 15), mode="corpus")
            self.assertEqual(turn.answer.status, "direct")
            self.assertEqual(count_rows(store), 1)
            self.assertEqual(len(issued), 1)
            self.assertIsNotNone(store.receipt(issued[0]))
            self.assertEqual(confirm.await_count, 1)
            self.assertEqual(model.decide.await_count, 3)
            self.assertEqual(sum(e["event"] == "tool_attempt" for e in turn.trace["events"]), 1)
            self.assertEqual(turn.trace["events"][-1]["usage_unknown"], 1)
            self.assertGreater(turn.trace["events"][-1]["tokens_charged"], turn.trace["events"][-1]["tokens_reported"])
