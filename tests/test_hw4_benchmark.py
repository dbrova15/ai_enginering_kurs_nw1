"""Перевірки агрегації вимірів ДЗ4 без зовнішніх викликів."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from evals.hw4.benchmark import summarize


class ModelTimingTests(unittest.TestCase):
    """Перевіряє облік кількох модельних спроб в одному запиті."""

    def test_error_result_pair_counts_once_but_retry_counts_separately(self):
        """Розрізняє термінальний дубль, повтор моделі та мережеву помилку."""
        row = {"id": "Q01", "trace_id": "fixture", "end_to_end_ms": 80,
               "first_sse_ms": 1, "cached": False, "outcome": "answer"}
        events = [
            {"event": "model_error", "duration_ms": 8, "code": "timeout"},
            {"event": "model_error", "duration_ms": 12, "decision": "retry", "ttft_ms": 4},
            {"event": "model_error", "duration_ms": 30, "decision": "error", "ttft_ms": 5},
            {"event": "model_result", "duration_ms": 30, "decision": "error", "ttft_ms": 5},
        ]
        trace = {"kind": "hw4_trace", "trace_id": "fixture", "usage_tokens_reported": 0, "events": events}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "trace.jsonl"
            path.write_text(json.dumps(trace) + "\n", encoding="utf-8")
            report = summarize({"rows": [row]}, path)
        self.assertEqual(report["stages_ms"]["model"]["p50"], 50)
        self.assertEqual(report["stages_ms"]["ttft"]["p50"], 4)
