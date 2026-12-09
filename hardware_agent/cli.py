"""Команди підготовки, спілкування й відновлення квитанції HW3."""

import argparse
import asyncio
import os
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

from hardware_agent.answers import QueryMode
from hardware_agent.compatibility.assessment import MODE, PROMPT, Assessment
from hardware_agent.compatibility.contracts import render
from hardware_agent.console import confirm
from hardware_agent.corpus import load_profile
from hardware_agent.feedback import FeedbackStore
from hardware_agent.limits import ContractFailure, Limits
from hardware_agent.loop import Agent
from hardware_agent.mcp_client import MetadataClient
from hardware_agent.model import LocalModel
from hardware_agent.session import Session
from hardware_agent.tools.contracts import load_prompts
from hardware_agent.tools.dispatch import Toolbox
from hardware_agent.tools.retrieval import checked_catalog, paths_for, prepare
from hardware_agent.tools.worker import SearchWorker
from hardware_rag.artifacts import canonical_json, read_json
from hardware_rag.config import ROOT

DEFAULT_PROFILE = ROOT / "config/hw3.json"
PROMPT_DIRECTORY = ROOT / "prompts/hw3/v5"
CONTRACT_DIRECTORY = ROOT / "prompts/hw3/v1"
LOCAL_MODELS = ("qwen3:8b", "qwen3:14b")


def parser() -> argparse.ArgumentParser:
    """Створює окремі команди з параметрами, доступними лише оператору CLI."""
    result = argparse.ArgumentParser(prog="main.py agent", description=__doc__)
    result.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    result.add_argument("--store", type=Path, default=Path.home() / ".hardware-research/hw3/feedback.sqlite3")
    commands = result.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare", help="Побудувати локальний Qdrant і MCP-каталог")
    chat = commands.add_parser("chat", help="Почати діалог з ізольованою пам'яттю")
    ask = commands.add_parser("ask", help="Один запит в окремій сесії")
    ask.add_argument("question")
    for command, default_mode in ((ask, "corpus"), (chat, "dialogue")):
        command.add_argument("--trace", type=Path)
        choices = ("corpus", "dialogue", MODE) if command is ask else ("corpus", "dialogue")
        command.add_argument("--mode", choices=choices, default=default_mode)
    receipt = commands.add_parser("receipt", help="Зчитати наявну квитанцію за ID")
    receipt.add_argument("operation_id")
    eval_command = commands.add_parser("eval", help="Запустити зафіксований контрольний набір")
    eval_command.add_argument("kind", choices=("scripted", "real"))
    eval_command.add_argument("--case", action="append", default=[])
    eval_command.add_argument("--run-name", required=True)
    return result


def local_model() -> LocalModel:
    """Зчитує .env-профіль лише для вже перевірених локальних сімейств."""
    model = os.environ.get("HW3_OLLAMA_MODEL", "qwen3:8b")
    port = int(os.environ.get("HW3_OLLAMA_PORT", "11434"))
    if model not in LOCAL_MODELS or not 1 <= port <= 65535:
        raise ValueError("Очікується підтримувана локальна модель Qwen3 та коректний порт")
    return LocalModel(model, port)


def _issued(operation_id: str) -> None:
    """Негайно показує користувачу ID до першої спроби запису в SQLite."""
    print(f"ID операції {operation_id}", flush=True)


async def _interactive(args) -> int:
    """Запускає CLI, перестворює пам'ять при /reset і закриває адаптери."""
    profile_path = args.profile.resolve()
    profile = load_profile(profile_path)
    checked_catalog(profile)
    model = local_model()
    worker = SearchWorker(profile_path)
    store = FeedbackStore(args.store)
    toolbox = Toolbox(worker, MetadataClient(profile), store, confirm, _issued)
    agent = Agent(model, toolbox, load_prompts(PROMPT_DIRECTORY, CONTRACT_DIRECTORY),
                  {"profile": profile.identity, "profile_id": profile.id}, profile.mask)
    session = Session()
    try:
        if args.command == "ask":
            await _print_turn(agent, session, args.question, args.trace, args.mode)
            return 0
        print("HardwareResearch HW3. /reset очищає контекст, /exit завершує діалог.")
        while True:
            try:
                question = input("> ").strip()
            except (EOFError, KeyboardInterrupt):
                return 0
            if question == "/exit":
                return 0
            if question == "/reset":
                session = Session()
                print("Контекст очищено.")
            elif question:
                await _print_turn(agent, session, question, args.trace, args.mode)
    finally:
        worker.close()
        await model.close()


async def _compatibility(args) -> int:
    """Запускає перевірку сумісності без відкриття SQLite або MCP-дій."""
    question = args.question.strip()
    if not question or len(question) > 1800:
        raise ValueError("Потрібен запит до 1800 символів")
    profile_path = args.profile.resolve()
    profile = load_profile(profile_path)
    checked_catalog(profile)
    rag, _ = paths_for(profile)
    index_id = read_json(rag.path("indexes") / "current.json")["index_id"]
    versions = {"profile": profile.identity, "profile_id": profile.id, "index_id": index_id}
    model, worker = local_model(), SearchWorker(profile_path)
    try:
        assessment = Assessment(model, worker, profile, ROOT / PROMPT, versions)
        result, evidence, trace = await assessment.ask(question)
        for line in render(result, evidence, profile.mask):
            print(line)
        print(f"ID перевірки {trace['run_id']}")
        _append_trace(args.trace, trace)
        return 2 if result.status == "unavailable" else 0
    finally:
        worker.close()
        await model.close()


async def _print_turn(agent: Agent, session: Session, question: str, trace_path: Path | None,
                      mode: QueryMode) -> None:
    """Рендерить результат і за запитом додає безпечний trace до JSONL."""
    if not question.strip() or len(question) > 1800:
        raise ValueError("Потрібен запит до 1800 символів")
    turn = await agent.ask(question.strip(), session, Limits(), date.today(), mode=mode)
    stop = turn.trace["events"][-1]["reason"]
    if stop != "complete" and turn.answer.claims:
        print("Доступні уривки після зупинки запиту.")
    for line in turn.lines():
        print(line)
    print(f"ID відповіді {turn.reply_id}")
    _append_trace(trace_path, turn.trace)


def _append_trace(trace_path: Path | None, trace: dict) -> None:
    """Додає безпечний trace одного запиту до JSONL за явної опції."""
    if trace_path:
        with trace_path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(canonical_json(trace) + "\n")


def main(argv: list[str] | None = None) -> int:
    """Обробляє локальні команди HW3 без змін у генерації ДЗ1–ДЗ2."""
    args = parser().parse_args(argv)
    load_dotenv(ROOT / ".env")
    try:
        if args.command == "prepare":
            result = prepare(load_profile(args.profile.resolve()))
            print(canonical_json(result))
        elif args.command == "receipt":
            receipt = FeedbackStore(args.store).receipt(args.operation_id)
            print(canonical_json({"status": "recorded", "feedback_id": receipt.feedback_id}
                                 if receipt else {"status": "not_recorded"}))
        elif args.command == "eval":
            from hardware_agent.evaluation.runner import run
            return asyncio.run(run(args))
        elif args.command == "ask" and args.mode == MODE:
            return asyncio.run(_compatibility(args))
        else:
            return asyncio.run(_interactive(args))
    except (ValueError, OSError, ContractFailure) as error:
        print(f"HW3: {error}")
        return 2
    return 0
