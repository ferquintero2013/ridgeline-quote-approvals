"""Review-and-approve API: roles, the three-step workflow, conflicts, audit, stubs."""
import sqlite3
from dataclasses import replace
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.settings import load_settings
from tests.conftest import stock_fixture_handler


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    settings = load_settings()
    app = create_app(settings, stock_transport=httpx.MockTransport(stock_fixture_handler))
    with TestClient(app) as c:
        assert c.post("/drafts/process").status_code == 200
        c.db_path = settings.database_path
        yield c


def as_user(user_id):
    return {"X-User-Id": user_id}


def approve(client, draft_id, user, comment=None):
    return client.post(f"/quotes/{draft_id}/approve", headers=as_user(user),
                       json={"comment": comment} if comment else None)


# -- processing ------------------------------------------------------------------------

def test_process_returns_routing_results(client):
    results = client.post("/drafts/process").json()  # resubmission: idempotent
    assert [r["status"] for r in results].count("duplicate") == 1
    assert len(client.get("/quotes", headers=as_user("S01")).json()) == 10


def test_every_quote_starts_with_specialist_review(client):
    quotes = client.get("/quotes", headers=as_user("S01")).json()
    statuses = {q["draft_id"]: q["status"] for q in quotes}
    assert statuses.pop("DQ-24110") == "duplicate"
    assert set(statuses.values()) == {"pending_specialist_review"}


def test_invalid_draft_is_rejected(client):
    assert client.post("/drafts/process", json={"drafts": [{"draft_id": "X"}]}).status_code == 422


# -- roles ------------------------------------------------------------------------------

def test_missing_or_unknown_user_is_401(client):
    assert client.get("/quotes").status_code == 401
    assert client.get("/quotes", headers=as_user("NOBODY")).status_code == 401


def test_manager_cannot_do_the_specialist_review(client):
    r = approve(client, "DQ-24102", "U01")
    assert r.status_code == 403 and "specialist" in r.json()["detail"]


def test_only_the_routed_approver_can_approve(client):
    approve(client, "DQ-24102", "S02")
    for wrong in ("U03", "U05", "S01"):  # other manager, the VP, a specialist
        assert approve(client, "DQ-24102", wrong).status_code == 403
    assert approve(client, "DQ-24102", "U01").status_code == 200


def test_backup_approver_acts_when_manager_is_out(client):
    approve(client, "DQ-24106", "S03")
    assert approve(client, "DQ-24106", "U02").status_code == 403  # out of office, not routed
    assert approve(client, "DQ-24106", "U04").json()["status"] == "pending_specialist_release"


def test_actionable_filter(client):
    approve(client, "DQ-24102", "S02")
    mine = client.get("/quotes?actionable=true", headers=as_user("U01")).json()
    assert [q["draft_id"] for q in mine] == ["DQ-24102"]


# -- workflow ---------------------------------------------------------------------------

def test_three_step_flow_for_approver_required(client):
    assert approve(client, "DQ-24102", "S02", "lines checked").json()["status"] == "pending_approver"
    assert approve(client, "DQ-24102", "U01").json()["status"] == "pending_specialist_release"
    done = approve(client, "DQ-24102", "S01").json()
    assert done["status"] == "approved"
    assert [(s["step"], s["decision"], s["decided_by"]) for s in done["steps"]] == [
        ("specialist_review", "approved", "S02"),
        ("approver", "approved", "U01"),
        ("specialist_release", "approved", "S01"),
    ]


def test_specialist_only_is_approved_in_one_step(client):
    assert approve(client, "DQ-24101", "S01").json()["status"] == "approved"


def test_reject_needs_a_reason(client):
    assert client.post("/quotes/DQ-24101/reject", headers=as_user("S01")).status_code == 400
    r = client.post("/quotes/DQ-24101/reject", headers=as_user("S01"), json={"comment": "customer withdrew"})
    assert r.json()["status"] == "rejected"


def test_finished_and_duplicate_quotes_cannot_be_approved(client):
    approve(client, "DQ-24101", "S01")
    assert approve(client, "DQ-24101", "S01").status_code == 409  # no double approval
    assert approve(client, "DQ-24110", "S01").status_code == 409  # duplicate: no approval request


def test_concurrent_approval_loses_with_409(client):
    service = client.app.state.service
    stale = service.store.get("DQ-24101")
    approve(client, "DQ-24101", "S01")
    from app.store import ConflictError
    with pytest.raises(ConflictError):
        service.store.transition(stale, new_status="approved", actor="S02", action="released")


def test_reprice_before_release_sends_quote_back(client):
    service = client.app.state.service
    approve(client, "DQ-24102", "S02")
    approve(client, "DQ-24102", "U01")

    # A new nightly export lands with a higher list price for a line on DQ-24102.
    snap = service.snapshots.get()
    products = dict(snap.products)
    products["RL142504"] = replace(products["RL142504"], list_price=products["RL142504"].list_price + 1)
    service.snapshots.get = lambda: replace(snap, products=products)

    r = approve(client, "DQ-24102", "S01").json()
    assert r["status"] == "pending_specialist_review"  # not released
    assert r["net_total"] != 132.46
    audit = client.get("/quotes/DQ-24102/audit", headers=as_user("S01")).json()
    assert audit[-1]["action"] == "repriced_before_release"
    assert "net_total" in audit[-1]["changes"]


# -- audit ------------------------------------------------------------------------------

def test_audit_records_who_what_when_and_status(client):
    approve(client, "DQ-24102", "S02", "ok")
    approve(client, "DQ-24102", "U01")
    log = client.get("/quotes/DQ-24102/audit", headers=as_user("S01")).json()
    assert [(e["actor"], e["action"], e["status_before"], e["status_after"]) for e in log] == [
        ("system", "draft_received", None, None),
        ("system", "priced", None, None),
        ("system", "stock_checked", None, None),
        ("system", "routed", None, "pending_specialist_review"),
        ("S02", "specialist_reviewed", "pending_specialist_review", "pending_approver"),
        ("U01", "approver_approved", "pending_approver", "pending_specialist_release"),
    ]
    assert all(e["at"] for e in log)
    assert log[4]["comment"] == "ok"


def test_duplicate_is_audited(client):
    log = client.get("/quotes/DQ-24110/audit", headers=as_user("S01")).json()
    assert log[-1]["action"] == "duplicate_detected"
    assert log[-1]["details"] == {"duplicate_of": "DQ-24102"}


def test_audit_log_is_append_only(client):
    conn = sqlite3.connect(client.db_path)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE audit_log SET actor = 'mallory'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM audit_log")
    conn.close()


# -- stubs and misc ---------------------------------------------------------------------

def test_edit_is_a_documented_stub(client):
    r = client.patch("/quotes/DQ-24103", headers=as_user("S01"), json={"lines": []})
    assert r.status_code == 501 and "reprice" in r.json()["detail"]


def test_unknown_quote_is_404(client):
    assert client.get("/quotes/NOPE", headers=as_user("S01")).status_code == 404


def test_detail_shows_routing_and_stock_notes(client):
    d = client.get("/quotes/DQ-24106", headers=as_user("S01")).json()
    assert d["routing"]["approver_chain"] == ["U02", "U04"]
    assert [n["line"] for n in d["stock_notes"]] == [1, 2, 3]
    assert Decimal(d["list_total"]) == Decimal("50160.00")


def test_health_reports_data_freshness(client):
    h = client.get("/health").json()
    assert h["reporting_export_age_hours"] == 31.5 and h["rules_version"] == "2026-10-01"


def test_stock_api_down_does_not_block_approval(tmp_path, monkeypatch):
    from app.stock_client import StockClient
    from tests.conftest import stock_down_handler

    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "down.db"))
    settings = load_settings()
    with TestClient(create_app(settings)) as c:
        service = c.app.state.service
        service.stock_client_factory = lambda policy: StockClient(
            "http://stock.test", policy, transport=httpx.MockTransport(stock_down_handler),
            sleep=lambda s: None)
        results = c.post("/drafts/process").json()

        unavailable = {"line": None, "reason": "stock unavailable after retries"}
        assert all(unavailable in r["specialist_review_flags"] for r in results if r["status"] != "duplicate")

        # Not blocked: quotes are open for review, and a person can approve them.
        assert approve(c, "DQ-24101", "S01", "stock confirmed by phone with DAL").json()["status"] == "approved"
        log = c.get("/quotes/DQ-24101/audit", headers=as_user("S01")).json()
        stock_entry = next(e for e in log if e["action"] == "stock_checked")
        assert stock_entry["details"]["api_attempts"] == 4
        assert stock_entry["details"]["flags"] == [unavailable]
