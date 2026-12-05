import copy
import json

import pytest

from app.clock import parse_timestamp
from app.reporting import load_snapshot
from app.settings import PROJECT_ROOT

DATA = PROJECT_ROOT / "data"
NOW = parse_timestamp("2026-10-12T09:30:00-05:00")  # fixed by the approval policy


@pytest.fixture(scope="session")
def snapshot():
    return load_snapshot(DATA / "reporting_db")


@pytest.fixture(scope="session")
def _drafts_raw():
    return json.loads((DATA / "draft_quotes.json").read_text(encoding="utf-8"))["drafts"]


@pytest.fixture
def drafts(_drafts_raw):
    """Sample drafts keyed by draft_id (a fresh copy per test, safe to mutate)."""
    return {d["draft_id"]: d for d in copy.deepcopy(_drafts_raw)}


@pytest.fixture
def now():
    return NOW


@pytest.fixture(scope="session")
def rules():
    from app.routing import load_rules

    return load_rules(PROJECT_ROOT / "config" / "approval_rules.yaml")


STOCK_FIXTURE = json.loads((DATA / "stock_fixture.json").read_text(encoding="utf-8"))


def stock_fixture_handler(request):
    """httpx MockTransport handler that answers like the stock API, from the fixture file."""
    import httpx

    parts = request.url.params["part_numbers"].split(",")
    return httpx.Response(200, json={
        "items": [STOCK_FIXTURE[p] for p in parts if p in STOCK_FIXTURE],
        "not_found": [p for p in parts if p not in STOCK_FIXTURE],
    })


def stock_down_handler(request):
    import httpx

    return httpx.Response(503, json={"error": "service_unavailable", "retry_after_seconds": 0})


def fake_stock_client(rules, handler=stock_fixture_handler):
    import httpx

    from app.stock_client import StockClient

    return StockClient("http://stock.test", rules.retry, transport=httpx.MockTransport(handler),
                       sleep=lambda s: None)


def make_draft(lines, *, draft_id="DQ-T0001", rfq_id="RFQ-T1", customer_id="C1002",
               discount=0, created_at="2026-10-12T09:00:00-05:00", prepared_by="S01"):
    """Build a synthetic draft. `lines` is a list of (part_number, quantity[, confidence])."""
    return {
        "draft_id": draft_id,
        "rfq_id": rfq_id,
        "customer_id": customer_id,
        "created_at": created_at,
        "prepared_by": prepared_by,
        "proposed_discount_pct": discount,
        "lines": [
            {
                "line": i,
                "part_number": ln[0],
                "description": "",
                "quantity": ln[1],
                "unit": ln[3] if len(ln) > 3 else "EA",
                "extraction_confidence": ln[2] if len(ln) > 2 else 0.97,
            }
            for i, ln in enumerate(lines, start=1)
        ],
    }
