"""Локальний бенчмарк SSE з відтворюваним навантаженням і публічними агрегатами."""

import argparse
import asyncio
import hashlib
import json
import math
import os
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from urllib.parse import urlparse

import httpx
from dotenv import dotenv_values


QUESTIONS = Path(__file__).with_name("questions.json")


def percentiles(values: list[float]) -> dict:
    """Рахує p50 і p99 методом найближчого рангу, показує розмір вибірки."""
    ordered = sorted(values)
    return {"n": len(ordered), **{f"p{p}": round(ordered[math.ceil(len(ordered) * p / 100) - 1], 3)
                                  if ordered else None for p in (50, 99)}}


async def sample(client: httpx.AsyncClient, question: dict, phase: str) -> dict:
    """Вимірює першу SSE-подію та повну відповідь без запису тексту питання чи відповіді."""
    row = {"id": question["id"], "phase": phase, "cached": False, "first_sse_ms": None}
    started = perf_counter()
    try:
        async with client.stream("POST", "/ask/stream", json={"question": question["question"]}) as response:
            row.update(http_status=response.status_code, trace_id=response.headers.get("x-trace-id"))
            if response.status_code != 200:
                await response.aread()
                row["outcome"] = response.json().get("code", "http_error")
            else:
                await _read_events(response, started, row)
    except (httpx.HTTPError, ValueError, KeyError):
        row["outcome"] = "invalid_transport"
    row["end_to_end_ms"] = round((perf_counter() - started) * 1000, 3)
    return row


async def _read_events(response: httpx.Response, started: float, row: dict) -> None:
    """Читає типізовані SSE-події й бере статус останньої відповіді."""
    name = None
    row["outcome"] = "stream_incomplete"
    async for line in response.aiter_lines():
        if line.startswith("event: "):
            name = line[7:]
        if not line.startswith("data: ") or name is None:
            continue
        if row["first_sse_ms"] is None:
            row["first_sse_ms"] = round((perf_counter() - started) * 1000, 3)
        payload = json.loads(line[6:])
        if name == "answer":
            row.update(outcome=payload["answer"]["status"], cached=payload["cached"],
                       partial=payload["partial"])
        elif name == "error":
            row["outcome"] = payload["code"]


async def run(args) -> dict:
    """Фіксує версію вибірки та запускає cold, A/B або конкурентний сценарій."""
    parsed = urlparse(args.url)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("Бенчмарк дозволяє тільки локальний HTTP API.")
    configured = os.environ.get("HW4_API_KEYS") or dotenv_values(args.env_file).get("HW4_API_KEYS")
    if not configured:
        raise ValueError("Вкажіть HW4_API_KEYS в оточенні або локальному env-файлі.")
    questions_raw = QUESTIONS.read_bytes()
    workload = json.loads(questions_raw)
    questions = workload["questions"]
    by_id = {q["id"]: q for q in questions}
    if len(questions) < 20 or len({q["question"] for q in questions}) != len(questions):
        raise ValueError("Вибірка потребує щонайменше 20 різних запитів.")
    rows = []
    profile = {"mode": args.mode, "label": args.label, "utc": datetime.now(UTC).isoformat(),
               "workload": workload["version"], "workload_sha256": hashlib.sha256(questions_raw).hexdigest(),
               "unique_questions": 0, "rows": rows}
    async with httpx.AsyncClient(base_url=args.url, trust_env=False, timeout=150,
                                 headers={"X-API-Key": configured.split(",")[0].strip()}) as client:
        if args.mode == "cold":
            rows.append(await sample(client, questions[0], "cold"))
        elif args.mode == "warmup":
            rows.append(await sample(client, {"id": "warmup", "question": "Які загальні функції описано для ESP32-S3?"},
                                     "warmup"))
        elif args.mode == "concurrent":
            rows.extend(await asyncio.gather(*(sample(client, q, "concurrent") for q in questions)))
        else:
            repeats = [] if args.mode == "unique" else [by_id[item] for item in workload["repeat_ids"]]
            rounds = 1 if args.mode == "unique" else args.rounds
            for round_index in range(rounds):
                for question in questions + repeats:
                    phase = "first_round" if round_index == 0 else "repeat_round"
                    rows.append(await sample(client, question, phase))
                    profile["unique_questions"] = len({row["id"] for row in rows})
                    if args.checkpoint is not None:
                        _save_checkpoint(args.checkpoint, profile)
                    if len(rows) % 10 == 0:
                        print(f"{args.label}: {len(rows)}/{rounds * (len(questions) + len(repeats))}", flush=True)
    profile["unique_questions"] = len({row["id"] for row in rows})
    return profile


def _save_checkpoint(path: Path, profile: dict) -> None:
    """Атомарно зберігає завершені виміри, щоб переривання не втратило вибірку."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _read_traces(path: Path | None) -> dict:
    """Індексує тільки структуровані trace з журналу API або Compose."""
    traces = {}
    if path is None:
        return traces
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if "{" not in line:
            continue
        try:
            event = json.loads(line[line.index("{"):])
        except json.JSONDecodeError:
            continue
        if event.get("kind") == "hw4_trace":
            traces[event["trace_id"]] = event
    return traces


def summarize(run_record: dict, trace_log: Path | None) -> dict:
    """Корелює HTTP-виміри з trace і підсумовує локальне usage та стадії."""
    traces = _read_traces(trace_log)
    rows = run_record["rows"]
    matched = [traces[row["trace_id"]] for row in rows if row.get("trace_id") in traces]
    stages: dict[str, list[float]] = {name: [] for name in ("search", "rerank", "model", "tools", "ttft")}
    usage = Counter()
    for trace in matched:
        usage["model_tokens_reported"] += trace["usage_tokens_reported"]
        total = Counter()
        first_model_token = None
        for event in trace["events"]:
            if event["event"] == "retrieval":
                total["search"] += event["search_ms"]
                if event.get("rerank_ms") is not None:
                    total["rerank"] += event["rerank_ms"]
                usage.update(embedding_calls=event["embedding_calls"], rerank_candidates=event["rerank_candidates"])
            # Термінальний model_error з decision=error дублюється в model_result.
            model_span = event["event"] == "model_result" or (
                event["event"] == "model_error" and event.get("decision") != "error"
            )
            if model_span and event.get("duration_ms") is not None:
                total["model"] += event["duration_ms"]
                if first_model_token is None and event.get("ttft_ms") is not None:
                    first_model_token = event["ttft_ms"]
            if event["event"] in {"tool_result", "tool_error"} and event.get("duration_ms") is not None:
                total["tools"] += event["duration_ms"]
            if event["event"] == "budget":
                usage["usage_unknown_attempts"] += event["usage_unknown"]
        for name, value in total.items():
            stages[name].append(value)
        if first_model_token is not None:
            stages["ttft"].append(first_model_token)
    first = {row["id"]: row for row in reversed(rows)}.values()
    return {
        "end_to_end_ms": percentiles([row["end_to_end_ms"] for row in rows]),
        "first_per_question_ms": percentiles([row["end_to_end_ms"] for row in first]),
        "first_sse_ms": percentiles([row["first_sse_ms"] for row in rows if row["first_sse_ms"] is not None]),
        "hit_ms": percentiles([row["end_to_end_ms"] for row in rows if row["cached"]]),
        "miss_ms": percentiles([row["end_to_end_ms"] for row in rows if not row["cached"]]),
        "outcomes": dict(Counter(row["outcome"] for row in rows)),
        "partial": sum(row.get("partial", False) for row in rows),
        "trace_matched": len(matched),
        "stages_ms": {name: percentiles(values) for name, values in stages.items()},
        "usage": dict(usage),
        "external_serving_cost_per_1000_usd": 0.0 if rows and len(matched) == len(rows) else None,
    }


def main() -> None:
    """Запускає вимірювання або доповнює збережений прогін trace-агрегатами."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--mode", choices=("sequential", "unique", "cold", "warmup", "concurrent"), default="sequential")
    parser.add_argument("--rounds", type=int, choices=range(2, 6), default=2)
    parser.add_argument("--label", default="local")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--trace-log", type=Path)
    parser.add_argument("--checkpoint", type=Path, help="Проміжний JSON для послідовного прогону")
    args = parser.parse_args()
    profile = json.loads(args.input.read_text(encoding="utf-8")) if args.input else asyncio.run(run(args))
    profile["summary"] = summarize(profile, args.trace_log)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(profile["summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
