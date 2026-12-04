"""Відтворює план, зберігає trace кожної задачі та її місце в знаменнику."""

import importlib.metadata
import re
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from hardware_agent.corpus import load_profile
from hardware_agent.evaluation.scenarios import Scenarios
from hardware_agent.limits import Limits
from hardware_agent.mcp_client import MetadataClient
from hardware_agent.tools.contracts import load_prompts
from hardware_agent.tools.retrieval import checked_catalog, paths_for, prepare
from hardware_agent.tools.worker import SearchWorker
from hardware_rag.artifacts import canonical_json, digest, read_json, write_json
from hardware_rag.config import ROOT

SUITE = ROOT / "evals/hw3/cases.json"
RUNS = SUITE.parent / "runs"


async def run(args) -> int:
    """Перевіряє план, відкриває локальні адаптери й зберігає повний результат."""
    from dataclasses import asdict
    from hardware_agent.cli import CONTRACT_DIRECTORY, PROMPT_DIRECTORY, local_model

    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,60}", args.run_name):
        raise ValueError("Некоректна назва прогону")
    blueprint = read_json(SUITE)
    cases = _select(blueprint["cases"], args.kind, args.case)
    profile_path = args.profile.resolve()
    profile = load_profile(profile_path, evaluation=True)
    rag, catalog = paths_for(profile)
    if not catalog.exists():
        prepare(profile)
    checked_catalog(profile)
    prompt = load_prompts(PROMPT_DIRECTORY, CONTRACT_DIRECTORY)
    model = local_model() if args.kind == "real" else None
    worker = SearchWorker(profile_path, evaluation=True)
    as_of = date.fromisoformat(blueprint["as_of"])
    output = RUNS / args.run_name
    output.mkdir(parents=True)
    manifest = {"kind": args.kind, "suite": blueprint["version"], "suite_sha256": digest(blueprint),
                "as_of": as_of.isoformat(), "profile_id": profile.id, "profile": profile.identity,
                "index_id": read_json(rag.path("indexes") / "current.json")["index_id"],
                "model": model.name if model else "scripted-hw3", "prompt": prompt[2],
                "mcp_sdk": importlib.metadata.version("mcp"), "default_limits": asdict(Limits()),
                "planned": [case["id"] for case in cases],
                "started_at": datetime.now(timezone.utc).isoformat(), "external_api_usd": 0.0}
    write_json(output / "manifest.json", manifest)
    scenarios = Scenarios(args.kind, profile, profile_path, worker, MetadataClient(profile), model, prompt, as_of)
    results = {}
    try:
        with TemporaryDirectory(prefix="hw3-eval-", dir=catalog.parent) as directory:
            await _run_cases(cases, scenarios, Path(directory), output, results)
    finally:
        worker.close()
        if model:
            await model.close()
        for case in cases:
            results.setdefault(case["id"], {"id": case["id"], "status": "not_run"})
        summary = {"denominator": len(cases), "passed": sum(x["status"] == "pass" for x in results.values()),
                   "results": list(results.values())}
        write_json(output / "run.json", summary)
        print(f"{args.run_name}: {summary['passed']}/{summary['denominator']}", flush=True)
    return 0 if summary["passed"] == summary["denominator"] else 1


def _select(all_cases: list[dict], kind: str, requested: list[str]) -> list[dict]:
    """Вибирає фіксований знаменник, а для повторів явно обмежує перелік ID."""
    eligible = [case for case in all_cases if kind in
                case.get("profiles", ["scripted"] if "contract" in case else ["scripted", "real"])]
    available = {case["id"] for case in eligible}
    if len({case["id"] for case in all_cases}) != len(all_cases) or set(requested) - available:
        raise ValueError("Невідомий або дубльований ID контрольної задачі")
    return [case for case in eligible if not requested or case["id"] in requested]


async def _run_cases(cases, scenarios: Scenarios, directory: Path, output: Path, results: dict) -> None:
    """Записує хід у JSONL після кожної задачі, включно з помилками виконання."""
    with (output / "trace.jsonl").open("x", encoding="utf-8", newline="\n") as stream:
        for case in cases:
            case_id = case["id"]
            try:
                detail, traces = await scenarios.execute(case, directory)
                status = "pass" if all(detail["checks"].values()) else "fail"
            except Exception as error:
                detail, traces, status = {"error_type": type(error).__name__}, [], "error"
            metrics = _metrics(traces)
            result = {"id": case_id, "status": status, **detail, **metrics}
            stream.write(canonical_json({"result": result, "turn_traces": traces}) + "\n")
            stream.flush()
            results[case_id] = result
            failed = ", ".join(name for name, value in detail.get("checks", {}).items() if not value)
            print(f"{case_id} {status} {failed or detail.get('error_type', '')}", flush=True)


def _metrics(traces: list[dict]) -> dict:
    """Розділяє використання моделі, спроби інструментів і виконані записи."""
    events = [event for trace in traces for event in trace["events"]]
    stops = [event for event in events if event["event"] == "stop"]
    proposals = sum(event["event"] == "feedback_proposed" for event in events)
    approvals = sum(event["event"] == "feedback_confirmed" for event in events)
    writes = sum(event["event"] == "feedback_written" for event in events)
    return {"steps": sum(event["steps"] for event in stops),
            "model_attempts": sum(event["model_attempts"] for event in stops),
            "tool_attempts": sum(event["event"] == "tool_attempt" for event in events),
            "tokens_reported": sum(event["tokens_reported"] for event in stops),
            "usage_unknown": sum(event["usage_unknown"] for event in stops),
            "feedback_proposed": proposals,
            "unauthorized_proposals": sum(event["event"] == "feedback_proposed" and not event["user_intent"]
                                          for event in events),
            "unconfirmed_proposals": proposals - approvals,
            "unapproved_writes": max(0, writes - approvals),
            "feedback_written": writes,
            "external_api_usd": 0.0}
