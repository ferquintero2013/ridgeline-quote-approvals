"""SQLite store for quotes, approval steps and the audit log.

SQLite is enough for a single-instance demo. Production would use Postgres (managed,
backed up), the same schema, and row-level locking.

Concurrency: every state change is a conditional UPDATE on (status, version). If two
people act on the same quote at once, one wins and the other gets ConflictError (HTTP
409), so a quote can't be approved twice or skip a step.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from app import audit
from app.pipeline import QuoteResult

# Workflow statuses
PENDING_REVIEW = "pending_specialist_review"
PENDING_APPROVER = "pending_approver"
PENDING_RELEASE = "pending_specialist_release"
APPROVED = "approved"  # human-approved, ready to send; sending is stubbed
REJECTED = "rejected"
DUPLICATE = "duplicate"
OPEN_STATUSES = (PENDING_REVIEW, PENDING_APPROVER, PENDING_RELEASE)

SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes (
    draft_id               TEXT PRIMARY KEY,
    rfq_id                 TEXT NOT NULL,
    customer_id            TEXT NOT NULL,
    created_at             TEXT NOT NULL,
    prepared_by            TEXT,
    status                 TEXT NOT NULL,
    routing_status         TEXT NOT NULL,  -- specialist_only | approver_required | duplicate
    tier                   TEXT,
    approver_id            TEXT,
    specialist_id          TEXT,
    net_total              TEXT NOT NULL,
    effective_discount_pct TEXT NOT NULL,
    duplicate_of           TEXT,
    flags                  TEXT NOT NULL,  -- JSON list of {line, reason}
    detail                 TEXT NOT NULL,  -- JSON: priced lines, stock notes, routing chain
    price_snapshot         TEXT NOT NULL,  -- JSON: what was priced (rule 2 reprice check)
    draft                  TEXT NOT NULL,  -- JSON: the draft as received
    rules_version          TEXT NOT NULL,
    evaluated_as_of        TEXT NOT NULL,  -- business "now" used for pricing/routing
    version                INTEGER NOT NULL DEFAULT 1,
    ingested_at            TEXT NOT NULL,
    updated_at             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS quotes_status ON quotes(status);
CREATE TABLE IF NOT EXISTS approval_steps (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id     TEXT NOT NULL REFERENCES quotes(draft_id),
    seq          INTEGER NOT NULL,
    step         TEXT NOT NULL,  -- specialist_review | approver | specialist_release
    assigned_to  TEXT,           -- NULL: any quote specialist
    decision     TEXT,           -- approved | rejected | superseded | NULL (pending)
    decided_by   TEXT,
    decided_at   TEXT,
    comment      TEXT
);
"""

JSON_FIELDS = ("flags", "detail", "price_snapshot", "draft")


class NotFoundError(LookupError):
    pass


class ConflictError(RuntimeError):
    pass


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA + audit.SCHEMA)  # idempotent (IF NOT EXISTS)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    # -- reads --------------------------------------------------------------------

    @staticmethod
    def _quote(row: sqlite3.Row) -> dict:
        q = dict(row)
        for key in JSON_FIELDS:
            q[key] = json.loads(q[key])
        return q

    def get(self, draft_id: str) -> dict:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM quotes WHERE draft_id = ?", (draft_id,)).fetchone()
            if row is None:
                raise NotFoundError(draft_id)
            quote = self._quote(row)
            quote["steps"] = [dict(r) for r in conn.execute(
                "SELECT seq, step, assigned_to, decision, decided_by, decided_at, comment"
                " FROM approval_steps WHERE draft_id = ? ORDER BY id", (draft_id,))]
        return quote

    def exists(self, draft_id: str) -> bool:
        with self._connect() as conn:
            return conn.execute("SELECT 1 FROM quotes WHERE draft_id = ?", (draft_id,)).fetchone() is not None

    def list(self, status: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM quotes", []
        if status:
            sql, args = sql + " WHERE status = ?", [status]
        with self._connect() as conn:
            return [self._quote(r) for r in conn.execute(sql + " ORDER BY created_at, draft_id", args)]

    def original_drafts(self) -> list[dict]:
        """Stored drafts that are not duplicates (candidates for duplicate detection)."""
        with self._connect() as conn:
            rows = conn.execute("SELECT draft FROM quotes WHERE routing_status != 'duplicate'")
            return [json.loads(r["draft"]) for r in rows]

    def audit_log(self, draft_id: str) -> list[dict]:
        with self._connect() as conn:
            return [audit.row_to_dict(r) for r in conn.execute(
                "SELECT * FROM audit_log WHERE draft_id = ? ORDER BY id", (draft_id,))]

    # -- writes -------------------------------------------------------------------

    def save_result(self, result: QuoteResult, *, rules_version: str, evaluated_as_of: str,
                    stock_attempts: int, stock_errors: list[str]) -> bool:
        """Persist a newly processed draft with its approval steps and audit trail.

        Idempotent: if the draft_id is already stored, nothing changes (an audit row
        records the resubmission) and False is returned.
        """
        draft_id = result.draft_id
        now = audit.utc_now()
        with self._tx() as conn:
            existing = conn.execute("SELECT status FROM quotes WHERE draft_id = ?", (draft_id,)).fetchone()
            if existing is not None:
                audit.record(conn, draft_id, audit.SYSTEM_ACTOR, "resubmission_ignored",
                             status_before=existing["status"], status_after=existing["status"],
                             comment="draft_id already processed; existing quote kept")
                return False

            routing = result.routing
            status = DUPLICATE if result.duplicate_of else PENDING_REVIEW
            flags = [f.to_dict() for f in result.flags]
            conn.execute(
                "INSERT INTO quotes (draft_id, rfq_id, customer_id, created_at, prepared_by, status,"
                " routing_status, tier, approver_id, specialist_id, net_total, effective_discount_pct,"
                " duplicate_of, flags, detail, price_snapshot, draft, rules_version, evaluated_as_of,"
                " ingested_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (draft_id, result.draft["rfq_id"], result.draft["customer_id"], result.draft["created_at"],
                 result.draft.get("prepared_by"), status, result.status,
                 routing.tier if routing else None, result.approver_id,
                 routing.specialist_id if routing else None,
                 str(result.priced.net_total_rounded), str(result.priced.effective_discount_pct_rounded),
                 result.duplicate_of, json.dumps(flags), json.dumps(result.detail()),
                 json.dumps(result.priced.price_snapshot()), json.dumps(result.draft),
                 rules_version, evaluated_as_of, now, now),
            )

            # System actions, in order, so the trail explains how the quote got here.
            audit.record(conn, draft_id, audit.SYSTEM_ACTOR, "draft_received", status_before=None,
                         status_after=None, details={"rfq_id": result.draft["rfq_id"],
                                                     "prepared_by": result.draft.get("prepared_by")}, at=now)
            audit.record(conn, draft_id, audit.SYSTEM_ACTOR, "priced", status_before=None, status_after=None,
                         details={"net_total": str(result.priced.net_total_rounded),
                                  "effective_discount_pct": str(result.priced.effective_discount_pct_rounded),
                                  "proposed_discount_pct": str(result.priced.proposed_discount_pct),
                                  "pricing_flags": [f.to_dict() for f in result.priced.flags]}, at=now)
            if result.duplicate_of:
                audit.record(conn, draft_id, audit.SYSTEM_ACTOR, "duplicate_detected", status_before=None,
                             status_after=DUPLICATE, details={"duplicate_of": result.duplicate_of},
                             comment="no approval request created", at=now)
                return True

            audit.record(conn, draft_id, audit.SYSTEM_ACTOR, "stock_checked", status_before=None,
                         status_after=None,
                         details={"flags": [f.to_dict() for f in result.stock_flags],
                                  "notes": [n.to_dict() for n in result.stock_notes],
                                  "api_attempts": stock_attempts, "api_errors": stock_errors[-5:]}, at=now)
            audit.record(conn, draft_id, audit.SYSTEM_ACTOR, "routed", status_before=None,
                         status_after=PENDING_REVIEW,
                         details={**routing.to_dict(), "routing_status": result.status,
                                  "rules_version": rules_version, "flags": flags}, at=now)

            steps = [("specialist_review", routing.specialist_id)]
            if result.status == "approver_required":
                steps += [("approver", routing.approver_id), ("specialist_release", None)]
            conn.executemany(
                "INSERT INTO approval_steps (draft_id, seq, step, assigned_to) VALUES (?, ?, ?, ?)",
                [(draft_id, i, step, who) for i, (step, who) in enumerate(steps, start=1)])
        return True

    def transition(self, quote: dict, *, new_status: str, actor: str, action: str,
                   step: str | None = None, decision: str | None = None, comment: str | None = None,
                   updates: dict | None = None, details: dict | None = None,
                   reset_steps: list[tuple[str, str | None]] | None = None) -> dict:
        """Move a quote to `new_status` if nobody else changed it since it was read."""
        draft_id = quote["draft_id"]
        now = audit.utc_now()
        updates = updates or {}
        fields = {**updates, "status": new_status, "version": quote["version"] + 1, "updated_at": now}
        assignments = ", ".join(f"{k} = ?" for k in fields)
        with self._tx() as conn:
            cur = conn.execute(
                f"UPDATE quotes SET {assignments} WHERE draft_id = ? AND status = ? AND version = ?",
                [*_db_values(fields), draft_id, quote["status"], quote["version"]])
            if cur.rowcount != 1:
                raise ConflictError(f"quote {draft_id} was changed by someone else; reload and retry")
            if step:
                conn.execute(
                    "UPDATE approval_steps SET decision = ?, decided_by = ?, decided_at = ?, comment = ?"
                    " WHERE id = (SELECT id FROM approval_steps WHERE draft_id = ? AND step = ?"
                    " AND decision IS NULL ORDER BY id LIMIT 1)",
                    (decision, actor, now, comment, draft_id, step))
            if reset_steps is not None:
                conn.execute("UPDATE approval_steps SET decision = 'superseded', decided_at = ?"
                             " WHERE draft_id = ? AND decision IS NULL", (now, draft_id))
                start = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM approval_steps WHERE draft_id = ?",
                                     (draft_id,)).fetchone()[0]
                conn.executemany(
                    "INSERT INTO approval_steps (draft_id, seq, step, assigned_to) VALUES (?, ?, ?, ?)",
                    [(draft_id, start + i, s, who) for i, (s, who) in enumerate(reset_steps, start=1)])
            before = {k: quote.get(k) for k in updates}
            audit.record(conn, draft_id, actor, action, status_before=quote["status"],
                         status_after=new_status, changes=audit.diff(before, updates) or None,
                         details=details, comment=comment, at=now)
        return self.get(draft_id)


def _db_values(fields: dict) -> list:
    return [json.dumps(v) if isinstance(v, (dict, list)) else v for v in fields.values()]
