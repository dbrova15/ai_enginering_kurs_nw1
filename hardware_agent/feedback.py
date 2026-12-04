"""Атомарний запис підтвердженого відгуку й читання квитанції."""

import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from uuid import uuid4

from hardware_agent.limits import ContractFailure, Stopped
from hardware_agent.tools.contracts import FeedbackArgs
from hardware_rag.artifacts import digest

SCHEMA = """
CREATE TABLE IF NOT EXISTS feedback (
    operation_id TEXT PRIMARY KEY,
    feedback_id TEXT NOT NULL UNIQUE,
    fingerprint TEXT NOT NULL,
    session_id TEXT NOT NULL,
    reply_id TEXT NOT NULL,
    rating INTEGER,
    correction TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""


@dataclass(frozen=True)
class Grant:
    """Підтвердження однієї дії, прив'язане до сесії й нормалізованих полів."""

    operation_id: str
    fingerprint: str

    @classmethod
    def confirmed(cls, session_id: str, args: FeedbackArgs):
        """Видає новий непрогнозований ID для щойно підтверджених параметрів."""
        return cls(uuid4().hex, _fingerprint(session_id, args))


@dataclass(frozen=True)
class Receipt:
    """Повертає лише факт запису, ідентифікатор і ознаку нового commit."""

    feedback_id: str
    created: bool = False


def _fingerprint(session_id: str, args: FeedbackArgs) -> str:
    """Обчислює відбиток дії й сесії після нормалізації аргументів."""
    return digest({"session_id": session_id, "action": "submit_feedback", "args": args.model_dump()})


class FeedbackStore:
    """Локальний SQLite, який створюється лише після явного підтвердження."""

    def __init__(self, path: Path):
        """Запам'ятовує обраний оператором шлях без запису на диск."""
        self.path = path.resolve()

    def record(self, grant: Grant, session_id: str, args: FeedbackArgs, deadline: float) -> Receipt:
        """Записує відгук і квитанцію в одній транзакції або повертає попередню."""
        fingerprint = _fingerprint(session_id, args)
        if grant.fingerprint != fingerprint or not re.fullmatch(r"[0-9a-f]{32}", grant.operation_id):
            raise ContractFailure("feedback_binding_mismatch")
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise Stopped("deadline")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            with closing(sqlite3.connect(self.path, timeout=min(remaining, 0.2))) as database, database:
                database.execute("BEGIN IMMEDIATE")
                database.execute(SCHEMA)
                row = database.execute("SELECT feedback_id, fingerprint FROM feedback WHERE operation_id=?",
                                       (grant.operation_id,)).fetchone()
                if row is not None:
                    if row[1] != fingerprint:
                        raise ContractFailure("feedback_binding_mismatch")
                    return Receipt(row[0])
                reply = Receipt(uuid4().hex, created=True)
                database.execute(
                    "INSERT INTO feedback (operation_id, feedback_id, fingerprint, session_id, reply_id,"
                    "rating, correction) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (grant.operation_id, reply.feedback_id, fingerprint, session_id,
                     args.reply_id, args.rating, args.correction))
                if monotonic() >= deadline:
                    raise Stopped("deadline")
            return reply
        except sqlite3.Error:
            raise ContractFailure("feedback_storage_error") from None

    def receipt(self, operation_id: str) -> Receipt | None:
        """Читає квитанцію за точним ID без можливості записати відгук."""
        if not re.fullmatch(r"[0-9a-f]{32}", operation_id):
            raise ValueError("Некоректний ID операції")
        row = self._read("SELECT feedback_id FROM feedback WHERE operation_id=?", (operation_id,))
        return Receipt(row[0][0]) if row else None

    def context(self, session_id: str) -> list[dict]:
        """Читає до трьох останніх відгуків лише для зазначеної активної сесії."""
        rows = self._read("SELECT reply_id, rating, substr(correction, 1, 240) FROM feedback "
                          "WHERE session_id=? ORDER BY rowid DESC LIMIT 3", (session_id,))
        return [{"reply_id": reply_id, "rating": rating, "correction": correction}
                for reply_id, rating, correction in reversed(rows)]

    def _read(self, query: str, parameters: tuple) -> list:
        """Виконує SELECT у query_only, дозволяючи SQLite відкотити hot journal."""
        if not self.path.exists():
            return []
        try:
            try:
                return self._select(query, parameters, "ro")
            except sqlite3.OperationalError as error:
                if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_READONLY_ROLLBACK:
                    raise
                return self._select(query, parameters, "rw")
        except sqlite3.OperationalError as error:
            if str(error) == "no such table: feedback":
                return []
            raise ContractFailure("feedback_storage_error") from None

    def _select(self, query: str, parameters: tuple, mode: str) -> list:
        """Читає наявну базу без SQL-запису та без її неявного створення."""
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=0.1)) as database:
            database.execute("PRAGMA query_only = ON")
            return database.execute(query, parameters).fetchall()
