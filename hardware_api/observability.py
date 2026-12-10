"""Структуровані trace, метрики та один операційний алерт."""

import json
import logging
from collections import Counter, deque
from collections.abc import Callable
from time import monotonic

from hardware_agent.trace import Trace


logger = logging.getLogger("uvicorn.error")
ALERT_FAILURES = 5
ALERT_WINDOW_SECONDS = 300

SAFE_FIELDS = frozenset({
    "attempt", "budget_reserved", "budget_used", "cache", "code", "decision", "duration_ms",
    "embedding_calls", "finish_reason", "input_tokens", "location", "model_attempts", "name", "output_tokens",
    "queue_depth", "rate_used", "reason", "rerank_candidates", "rerank_ms", "search_ms", "status", "step",
    "steps", "tokens", "tokens_charged", "tokens_reported", "ttft_ms", "usage", "usage_unknown", "wait_ms",
    "provider", "requested_model", "actual_model", "history_count",
})


class Observability:
    """Збирає обмежені агрегати, журнал запитів і спрацювання алерту."""

    def __init__(self, *, clock=monotonic, log=logger, notify: Callable[[dict], None] | None = None):
        """Ініціалізує метрики, вікно помилок і необов’язковий канал алерту."""
        self.clock = clock
        self.log = log
        self.notify = notify
        self.counts = Counter()
        self.latencies = deque(maxlen=2048)
        self.job_latencies = deque(maxlen=2048)
        self.failures = deque(maxlen=ALERT_FAILURES)
        self.last_alert = float("-inf")
        self.active = 0
        self.waiting = 0

    def trace(self, observe=None) -> Trace:
        """Створює trace API й починає вимірювання із gateway."""
        trace = Trace({}, observe=observe)
        trace.emit("gateway")
        return trace

    def finish(self, trace: Trace, outcome: str, *, source: str = "query") -> None:
        """Завершує trace та обліковує тривалість окремо для кожного виду роботи."""
        duration_ms = round((monotonic() - trace.started) * 1000, 3)
        self.counts[f"{source}_requests"] += 1
        if source == "query":
            self.latencies.append(duration_ms)
        elif source == "job":
            self.job_latencies.append(duration_ms)
        self.counts[f"outcome.{outcome}"] += 1
        events = [_safe_event(event) for event in trace.events]
        known_tokens = sum(event.get("tokens") or 0 for event in events
                           if event["event"] == "model_result" or
                           event["event"] == "model_error" and event.get("decision") == "retry")
        for event in events:
            if event["event"] == "model_error" and event.get("code") == "429":
                self.counts["provider_429"] += 1
            if event["event"] in ("guard_block", "tool_blocked"):
                self.counts["guardrail_blocks"] += 1
            if event["event"] == "cache_hit":
                self.counts["cache_hits"] += 1
            if event["event"] == "response":
                self.counts["answer_responses"] += 1
                self.counts["answers_not_found"] += event["status"] == "not_found"
            if event["event"] == "budget":
                self.counts["budget_tokens_charged"] += event["budget_used"]
                known_tokens = event.get("tokens_reported", known_tokens)
        self.counts["model_tokens_reported"] += known_tokens
        payload = {"kind": "hw4_trace", "trace_id": trace.run_id, "outcome": outcome, "source": source,
                   "duration_ms": duration_ms,
                   "external_cost_usd": (None if trace.versions.get("provider", "ollama") != "ollama"
                                         and not any(event["event"] == "cache_hit" for event in events) else 0.0),
                   "usage_tokens_reported": known_tokens, "events": events}
        self.log.info("%s", json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        if outcome == "provider_unavailable":
            self._handle_failure(trace.run_id)

    def snapshot(self, jobs_waiting: int) -> dict:
        """Повертає агрегати чотирьох сигналів без міток користувачів."""
        answers = self.counts["answer_responses"]
        return {"traffic": {"requests": self.counts["query_requests"], "cache_hits": self.counts["cache_hits"],
                            "job_executions": self.counts["job_requests"], "service_requests": self.counts["service_requests"]},
                "latency": {**_latency_summary(self.latencies), "jobs": _latency_summary(self.job_latencies)},
                "errors": {"provider_429": self.counts["provider_429"],
                           "guardrail_blocks": self.counts["guardrail_blocks"],
                           "not_found_rate": self.counts["answers_not_found"] / answers if answers else 0.0,
                           "terminal": dict(sorted((key[8:], value) for key, value in self.counts.items()
                                                   if key.startswith("outcome.")))},
                "saturation": {"active": self.active, "waiting": self.waiting, "jobs_pending": jobs_waiting,
                               "rate_rejected": self.counts["outcome.rate_limit"],
                               "budget_rejected": self.counts["outcome.daily_budget"],
                               "budget_tokens_charged": self.counts["budget_tokens_charged"]}}

    def _handle_failure(self, trace_id: str) -> None:
        """Записує алерт і планує доставку раз на вікно після досягнення порога."""
        now = self.clock()
        while self.failures and self.failures[0] < now - ALERT_WINDOW_SECONDS:
            self.failures.popleft()
        self.failures.append(now)
        if len(self.failures) < ALERT_FAILURES or now - self.last_alert < ALERT_WINDOW_SECONDS:
            return
        self.last_alert = now
        alert = {"kind": "hw4_alert", "code": "provider_unavailable", "failures": len(self.failures),
                 "window_seconds": ALERT_WINDOW_SECONDS, "trace_id": trace_id,
                 "operator_action": "Перевірити доступність провайдера й останні trace."}
        self.log.warning("%s", json.dumps(alert, ensure_ascii=False, separators=(",", ":")))
        if self.notify is not None:
            self.notify(alert)


def _latency_summary(latencies: deque) -> dict:
    """Збирає p50 та p99 за завершеними операціями одного виду."""
    values = sorted(latencies)
    size = len(values)
    return {"n": size, "p50_ms": values[(size - 1) // 2] if size else None,
            "p99_ms": values[(size * 99 - 1) // 100] if size else None}


def _safe_event(event: dict) -> dict:
    """Пропускає у журнал лише службові поля з контрольованою довжиною."""
    return {"event": event["event"], "ms": event["ms"],
            **{key: value for key, value in event.items() if key in SAFE_FIELDS
               and (value is None or isinstance(value, (int, float, bool))
                    or isinstance(value, str) and value.isascii() and len(value) <= 64
                    and all(char.isalnum() or char in ("_-./:" if key in {"requested_model", "actual_model"}
                                                      else "_-.") for char in value))}}
