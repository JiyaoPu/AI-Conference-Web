from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable
from .redaction import redact_secrets


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY, run_id TEXT, at REAL, kind TEXT, message TEXT)")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, run: dict) -> dict:
        with self.connect() as db:
            db.execute("INSERT INTO runs VALUES (?, ?)", (run["id"], json.dumps(run, ensure_ascii=False)))
        self.event(run["id"], "created", "Proposal uploaded; research run queued.")
        return run

    def get(self, run_id: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT body FROM runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise KeyError(run_id)
        return json.loads(row[0])

    def list(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT body FROM runs ORDER BY rowid DESC").fetchall()
        return [json.loads(row[0]) for row in rows]

    def mutate(self, run_id: str, change: Callable[[dict], None]) -> dict:
        with self.connect() as db:
            # Reserve the write before reading so callback/heartbeat updates
            # cannot replace each other's changes to the JSON state body.
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT body FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise KeyError(run_id)
            run = json.loads(row[0])
            change(run)
            run["updated_at"] = time.time()
            db.execute("UPDATE runs SET body=? WHERE id=?", (json.dumps(run, ensure_ascii=False), run_id))
        return run

    def update(self, run_id: str, **fields) -> dict:
        return self.mutate(run_id, lambda run: run.update(fields))

    def event(self, run_id: str, kind: str, message: str):
        with self.connect() as db:
            db.execute("INSERT INTO events(run_id,at,kind,message) VALUES (?,?,?,?)",
                       (run_id, time.time(), kind, redact_secrets(message[:12000])))

    def events(self, run_id: str) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT seq,at,kind,message FROM events WHERE run_id=? ORDER BY seq DESC LIMIT 200", (run_id,)).fetchall()
        return [dict(zip(("seq", "at", "kind", "message"), row)) for row in reversed(rows)]
