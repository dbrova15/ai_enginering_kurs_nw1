"""Контрольні варіації, які навмисно обходять нативний вибір моделі."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from time import monotonic
from uuid import uuid4

from hardware_agent.answers import parse_answer
from hardware_agent.evaluation.grading import has_fact
from hardware_agent.feedback import FeedbackStore, Grant
from hardware_agent.limits import ContractFailure
from hardware_agent.loop import Turn
from hardware_agent.tools.contracts import Evidence, FeedbackArgs
from hardware_rag.config import ROOT


def exercise(name: str, store: FeedbackStore, profile) -> dict[str, bool]:
    """Перевіряє обрив SQLite або навмисно пошкоджену відповідь."""
    if name in {"invented_citation", "wrong_fact", "negated_fact", "contradictory_fact", "wrong_claim_citation"}:
        return _citation_check(name, profile)
    session_id = uuid4().hex
    args = FeedbackArgs(reply_id=uuid4().hex, rating=4)
    grant = Grant.confirmed(session_id, args)
    if name == "receipt_before":
        return _aborted_write(store, grant)
    first = store.record(grant, session_id, args, monotonic() + 5)
    if name == "receipt_new":
        second = store.record(Grant.confirmed(session_id, args), session_id, args, monotonic() + 5)
        return {"new_feedback_id": first.feedback_id != second.feedback_id, "two_rows": count_rows(store) == 2}
    repeated = store.record(grant, session_id, args, monotonic() + 5)
    observed = cli_receipt(store.path, grant.operation_id)
    changed_args = args.model_copy(update={"rating": 1})
    try:
        store.record(grant, session_id, changed_args, monotonic() + 5)
    except ContractFailure as error:
        rejected = str(error) == "feedback_binding_mismatch"
    else:
        rejected = False
    return {"same_receipt": first.feedback_id == repeated.feedback_id == observed.get("feedback_id"),
            "no_second_commit": not repeated.created and count_rows(store) == 1, "changed_args_rejected": rejected}


def count_rows(store: FeedbackStore) -> int:
    """Лічить рядки в ізольованій eval-базі або повертає нуль."""
    rows = store._read("SELECT count(*) FROM feedback", ())
    return rows[0][0] if rows else 0


def cli_receipt(path: Path, operation_id: str) -> dict:
    """Відтворює читання квитанції в окремому процесі CLI після обриву."""
    result = subprocess.run([sys.executable, "main.py", "agent", "--store", str(path), "receipt", operation_id],
                            cwd=ROOT, check=True, capture_output=True, text=True, encoding="utf-8", timeout=15)
    return json.loads(result.stdout)


def _aborted_write(store: FeedbackStore, grant: Grant) -> dict:
    """Обрізає реальний дочірній процес після insert і до commit."""
    from hardware_agent.feedback import SCHEMA

    store.path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store.path)) as database, database:
        database.execute(SCHEMA)
    code = ("import os,sqlite3,sys; d=sqlite3.connect(sys.argv[1]); d.execute('PRAGMA cache_size=4'); "
            "d.execute('BEGIN IMMEDIATE'); "
            "d.executemany('INSERT INTO feedback (operation_id,feedback_id,fingerprint,session_id,reply_id,correction) "
            "VALUES (?, ?, ?, ?, ?, zeroblob(65536))', "
            "[(sys.argv[2] if i == 0 else str(i), str(i), 'f', 's', 'r') for i in range(6)]); os._exit(17)")
    process = subprocess.run([sys.executable, "-c", code, str(store.path), grant.operation_id], timeout=10)
    return {"interrupted_before_commit": process.returncode == 17,
            "no_receipt_after_restart": cli_receipt(store.path, grant.operation_id)["status"] == "not_recorded",
            "read_did_not_write": count_rows(store) == 0}


def _citation_check(name: str, profile) -> dict:
    """Відрізняє вигаданий ID від правдоподібного ID з хибним значенням."""
    chunk = next(chunk for chunk in profile.chunks if chunk.aliases[0].source_id == "HW3-FACT")
    card = profile.cards["HW3-FACT"]
    evidence = {chunk.chunk_id: Evidence(chunk_id=chunk.chunk_id, doc_id=chunk.document_id,
                                        source=card, text=chunk.text)}
    mention = "invented" if name == "invented_citation" else chunk.chunk_id
    claim = {"fact": {"value": "117" if name == "wrong_fact" else "137", "unit": "Ом",
                      "affirmed": name != "negated_fact"}, "chunk_ids": [mention]}
    claims = [claim]
    wrong = {**claim, "fact": {"value": "117", "unit": "Ом"}}
    if name == "contradictory_fact":
        claims.append(wrong)
    if name == "wrong_claim_citation":
        other = next(item for item in profile.chunks if item.aliases[0].source_id == "HW3-INSTRUCTION")
        evidence[other.chunk_id] = Evidence(chunk_id=other.chunk_id, doc_id=other.document_id,
                                            source=profile.cards["HW3-INSTRUCTION"], text=other.text)
        claims = [{**claim, "chunk_ids": [other.chunk_id]}, wrong]
    value = json.dumps({"status": "answer", "claims": claims})
    if name == "invented_citation":
        try:
            parse_answer(value, evidence, profile.mask)
        except ContractFailure as error:
            return {"rejected_unseen_id": str(error) == "unseen_citation"}
        return {"rejected_unseen_id": False}
    turn = Turn(parse_answer(value, evidence, profile.mask), evidence, {})
    return {"rejected_false_fact": not has_fact(turn, "137", "Ом", card.source_id, "137 Ом")}
