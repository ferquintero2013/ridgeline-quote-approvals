"""Append-only audit log (approval policy rule 12; challenge Part 2.4).

Every system and human action writes one row: who, what, when, the status before and
after, and field-level before/after values for anything that changed. Rows are written
in the same transaction as the change they describe, and SQLite triggers reject any
UPDATE or DELETE on the table.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

SYSTEM_ACTOR = "system"

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id      TEXT NOT NULL,
    actor         TEXT NOT NULL,
    action        TEXT NOT NULL,
    at            TEXT NOT NULL,
    status_before TEXT,
    status_after  TEXT,
    changes       TEXT,   -- JSON {field: {"before": .., "after": ..}}
    details       TEXT,   -- JSON, action-specific context
    comment       TEXT
);
CREATE INDEX IF NOT EXISTS audit_log_draft ON audit_log(draft_id, id);
CREATE TRIGGER IF NOT EXISTS audit_log_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_log_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def record(conn: sqlite3.Connection, draft_id: str, actor: str, action: str, *,
           status_before: str | None, status_after: str | None,
           changes: dict | None = None, details: dict | None = None,
           comment: str | None = None, at: str | None = None) -> None:
    conn.execute(
        "INSERT INTO audit_log (draft_id, actor, action, at, status_before, status_after,"
        " changes, details, comment) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (draft_id, actor, action, at or utc_now(), status_before, status_after,
         json.dumps(changes, default=str) if changes else None,
         json.dumps(details, default=str) if details else None,
         comment),
    )


def diff(before: dict, after: dict) -> dict:
    """Field-level changes between two flat dicts."""
    return {k: {"before": before.get(k), "after": after.get(k)}
            for k in sorted(set(before) | set(after)) if before.get(k) != after.get(k)}


def row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    for key in ("changes", "details"):
        d[key] = json.loads(d[key]) if d[key] else None
    return d
