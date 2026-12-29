"""SQLite storage for users, sessions, runs and the edit audit trail."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    pw_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    client TEXT NOT NULL,
    command TEXT NOT NULL,
    args TEXT NOT NULL,
    status TEXT NOT NULL,
    username TEXT NOT NULL,
    created TEXT NOT NULL,
    started TEXT,
    finished TEXT,
    exit_code INTEGER
);
CREATE INDEX IF NOT EXISTS runs_client ON runs(client, id);
CREATE TABLE IF NOT EXISTS client_status (
    client TEXT PRIMARY KEY,
    steps TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS edits (
    id INTEGER PRIMARY KEY,
    client TEXT NOT NULL,
    path TEXT NOT NULL,
    username TEXT NOT NULL,
    at TEXT NOT NULL
);
"""


def now() -> str:
    """Current local time as stored in the database."""
    return datetime.now().isoformat(timespec="seconds")


class Database:
    """One SQLite file; a connection is opened per operation so any thread may use it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as con:
            con.executescript(_SCHEMA)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.path, timeout=30)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        try:
            with con:
                yield con
        finally:
            con.close()

    def query(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        with self.connect() as con:
            return [dict(r) for r in con.execute(sql, params)]

    def one(self, sql: str, *params: Any) -> dict[str, Any] | None:
        rows = self.query(sql, *params)
        return rows[0] if rows else None

    def execute(self, sql: str, *params: Any) -> int:
        """Run one statement; returns the last inserted row id."""
        with self.connect() as con:
            return con.execute(sql, params).lastrowid or 0

    def save_steps(self, client: str, steps: list[dict]) -> None:
        self.execute("INSERT OR REPLACE INTO client_status (client, steps) VALUES (?, ?)", client, json.dumps(steps))

    def saved_steps(self, client: str) -> list[dict]:
        """Pipeline steps as last seen; empty for a client never opened here."""
        row = self.one("SELECT steps FROM client_status WHERE client = ?", client)
        return json.loads(row["steps"]) if row else []

    def record_edit(self, client: str, path: str, username: str) -> None:
        self.execute("INSERT INTO edits (client, path, username, at) VALUES (?, ?, ?, ?)", client, path, username, now())
