"""Перевіряє збереження результатів і бюджету при фатальній автентифікації."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hardware_rag.config import RagConfig
from hardware_rag.evaluation.runner import run_answers
from hardware_rag.generation.budget import Budget
from hardware_rag.generation.client import LlmClient
from rag_fixtures import Words, chunk
from test_rag_evaluation import cases_fixture
from test_rag_generation import valid_answer


class RAGAuthenticationTests(unittest.TestCase):
    """Використовує тестовий транспорт із контрольованою відповіддю 401/403."""

    def test_generator_auth_error_stops_other_cases(self):
        """Перша спроба лишається в артефактах, решта кейсів має нуль викликів."""
        records, quality, generator, judge, budget = self._run(401, fail_judge=False)
        self.assertEqual(quality["count"], 3)
        self.assertFalse(quality["complete"])
        self.assertEqual(generator.call_count, 1)
        self.assertEqual(judge.call_count, 0)
        self.assertEqual(budget.unknown_calls, 1)
        self.assertIn("HTTP=401", records[0]["result"]["attempts"][0]["error"])
        self.assertEqual([row["result"]["error"] for row in records[1:]],
                         ["provider_authentication_aborted"] * 2)

    def test_judge_forbidden_stops_generator_and_judge(self):
        """Зберігає валідну відповідь першого кейса та не викликає жодну роль повторно."""
        records, quality, generator, judge, budget = self._run(403, fail_judge=True)
        self.assertEqual((generator.call_count, judge.call_count), (1, 1))
        self.assertEqual(budget.unknown_calls, 1)
        self.assertFalse(quality["complete"])
        self.assertEqual(records[0]["result"]["status"], "success")
        self.assertIn("HTTP=403", records[0]["judge_attempts"][0]["error"])
        self.assertEqual(records[1]["result"]["error"], "provider_authentication_aborted")

    def _run(self, status: int, *, fail_judge: bool):
        """Збирає малий синтетичний прогін із бюджетом і контрольованою відмовою."""
        error = RuntimeError("службова відповідь провайдера")
        error.status_code = status
        answer = SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=8), model="gpt-4o-mini",
            choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=valid_answer(), refusal=None))],
        )
        generator = Mock(return_value=answer) if fail_judge else Mock(side_effect=error)
        judgement = Mock(side_effect=error)
        config = RagConfig(paid_enabled=True, pricing_date="2026-12-08", pricing_provider="openai",
                           price_source="https://example.invalid")
        tokenizer, budget = Words(), Budget(0.1, 0.15, 0.6)
        with patch.dict(os.environ, {"LLM_PROVIDER": "openai", "OPENAI_API_KEY": "fixture"}, clear=True):
            model = LlmClient(config, tokenizer, budget, transport=_transport(generator))
            judge_client = LlmClient(config, tokenizer, budget, judge=True, transport=_transport(judgement))
            judge = SimpleNamespace(client=judge_client, faithful=lambda *_args: judge_client.call([], {}))
            retriever = SimpleNamespace(search=lambda *_args: [{"chunk": chunk(), "score": 0.9}])
            records, quality = run_answers(retriever, cases_fixture()[:3], "fixture", model, tokenizer, config, judge)
        return records, quality, generator, judgement, budget


def _transport(create):
    """Пов’язує mock із формою SDK без мережевого клієнта."""
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
