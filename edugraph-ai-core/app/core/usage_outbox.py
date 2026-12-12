"""Durable, metadata-only usage events on the existing persistent data volume."""
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from app.config import settings


@contextmanager
def database(*, timeout=5.0):
    path = Path(settings.RAW_DATA_DIR) / ".ai-usage-outbox.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=timeout)) as connection:
        with connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT NOT NULL,
                statement TEXT NOT NULL, parameters TEXT NOT NULL, created_at TEXT NOT NULL
            )""")
            yield connection


def enqueue(statement, parameters):
    fields = parameters["fields"]
    payload = {**parameters, "fields": {**fields, "created_at": fields["created_at"].isoformat()}}
    with database() as connection:
        cursor = connection.execute(
            "INSERT INTO events (call_id, statement, parameters, created_at) VALUES (?, ?, ?, ?)",
            (parameters["id"], statement, json.dumps(payload), fields["created_at"].isoformat()),
        )
        return cursor.lastrowid


def acknowledge(call_id, sequence):
    # A completion/rejection contains the full record and supersedes earlier writes.
    with database() as connection:
        connection.execute("DELETE FROM events WHERE call_id = ? AND sequence <= ?", (call_id, sequence))


def pending(limit=100):
    with database() as connection:
        rows = connection.execute(
            "SELECT sequence, statement, parameters FROM events ORDER BY sequence LIMIT ?", (limit,),
        ).fetchall()
    events = []
    for sequence, statement, payload in rows:
        parameters = json.loads(payload)
        parameters["fields"]["created_at"] = datetime.fromisoformat(parameters["fields"]["created_at"])
        events.append((sequence, statement, parameters))
    return events


def has_pending(start, end, *, timeout=5.0):
    with database(timeout=timeout) as connection:
        return connection.execute(
            "SELECT 1 FROM events WHERE created_at >= ? AND created_at < ? LIMIT 1",
            (start.isoformat(), end.isoformat()),
        ).fetchone() is not None


def sync_state(intervals, *, timeout=5.0):
    # sqlite_sequence survives DELETE/acknowledge, unlike max(events.sequence).
    # Read the watermark and pending flag in one SQLite statement/snapshot.
    where = " OR ".join("(created_at >= ? AND created_at < ?)" for _ in intervals) or "0"
    parameters = [bound.isoformat() for interval in intervals for bound in interval]
    with database(timeout=timeout) as connection:
        generation, pending = connection.execute(
            "SELECT coalesce((SELECT seq FROM sqlite_sequence WHERE name = 'events'), 0), "
            f"EXISTS(SELECT 1 FROM events WHERE {where})",
            parameters,
        ).fetchone()
    return generation, bool(pending)
