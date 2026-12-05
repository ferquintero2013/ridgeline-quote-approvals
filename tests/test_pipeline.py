"""End to end on the sample drafts: the golden routing results (Deliverable 1)."""
import json

from app.pipeline import Pipeline, dumps_results
from tests.conftest import fake_stock_client, stock_down_handler

STALE = "stock reading is 49.5h old (as of 2026-10-10T08:00:00-05:00); confirm availability"

GOLDEN = [
    ("DQ-24101", "specialist_only", "435.23", "8.00", None, [], None),
    ("DQ-24102", "approver_required", "132.46", "18.00", "U01", [], None),
    ("DQ-24103", "approver_required", "728.80", "26.22", "U05",
     [{"line": 3, "reason": "part RL120374 not found in stock API"}], None),
    ("DQ-24104", "approver_required", "2191.00", "30.00", "U05", [{"line": 1, "reason": STALE}], None),
    ("DQ-24105", "specialist_only", "471.20", "5.00", None,
     [{"line": 3, "reason": "extraction confidence 0.62"}], None),
    ("DQ-24106", "approver_required", "47652.00", "5.00", "U04", [], None),
    ("DQ-24107", "approver_required", "456.54", "15.38", "U01",
     [{"line": 1, "reason": "contract price expired 2025-12-31; list price used"}], None),
    ("DQ-24108", "specialist_only", "1517.40", "10.00", None,
     [{"line": 1, "reason": "out of stock in all warehouses"}], None),
    ("DQ-24109", "approver_required", "1409.86", "18.36", "U04",
     [{"line": 3, "reason": "extraction confidence 0.79"}, {"line": 6, "reason": STALE}], None),
    ("DQ-24110", "duplicate", "132.46", "18.00", None, [], "DQ-24102"),
]
KEYS = ["draft_id", "status", "net_total", "effective_discount_pct", "approver_id",
        "specialist_review_flags", "duplicate_of"]


def run(drafts, snapshot, rules, now, handler=None):
    kwargs = {"handler": handler} if handler else {}
    with fake_stock_client(rules, **kwargs) as client:
        results, _ = Pipeline(snapshot, rules, client).process(list(drafts.values()), now)
    return results


def test_golden_routing_results(drafts, snapshot, rules, now):
    output = json.loads(dumps_results([r.to_output() for r in run(drafts, snapshot, rules, now)]))
    expected = [dict(zip(KEYS, row)) for row in GOLDEN]
    for e in expected:
        e["net_total"] = float(e["net_total"])
        e["effective_discount_pct"] = float(e["effective_discount_pct"])
    assert output == expected


def test_output_file_format(drafts, snapshot, rules, now):
    text = dumps_results([r.to_output() for r in run(drafts, snapshot, rules, now)])
    data = json.loads(text)
    assert [d["draft_id"] for d in data] == [f"DQ-{n}" for n in range(24101, 24111)]  # input order
    assert all(list(d) == KEYS for d in data)                                      # exactly 7 keys
    assert '"net_total": 47652.00' in text and '"effective_discount_pct": 8.00' in text  # 2 decimals
    assert all(isinstance(d["net_total"], float) for d in data)                    # numbers, not strings


def test_duplicate_detected_even_if_batch_is_out_of_order(drafts, snapshot, rules, now):
    reversed_drafts = dict(reversed(list(drafts.items())))
    results = {r.draft_id: r for r in run(reversed_drafts, snapshot, rules, now)}
    assert results["DQ-24110"].duplicate_of == "DQ-24102"
    assert results["DQ-24102"].duplicate_of is None


def test_stock_api_down_flags_every_quote_and_still_routes(drafts, snapshot, rules, now):
    results = run(drafts, snapshot, rules, now, handler=stock_down_handler)
    by_id = {r.draft_id: r.to_output() for r in results}
    for draft_id, out in by_id.items():
        if out["status"] == "duplicate":
            continue
        assert {"line": None, "reason": "stock unavailable after retries"} in out["specialist_review_flags"]
    # Routing is unaffected: stock problems go to the specialist, not to a different approver.
    assert by_id["DQ-24104"]["approver_id"] == "U05"
    assert by_id["DQ-24101"]["status"] == "specialist_only"


def test_day_old_reporting_data_is_accepted_and_older_than_36h_is_flagged(drafts, snapshot, rules, now):
    from dataclasses import replace
    from datetime import timedelta

    # A day old (24h): within the 36h limit, nothing extra is flagged.
    day_old = replace(snapshot, exported_at=now - timedelta(hours=24))
    baseline = {r.draft_id: r.to_output() for r in run(drafts, snapshot, rules, now)}
    assert {r.draft_id: r.to_output() for r in run(drafts, day_old, rules, now)} == baseline

    # 37h old: every routed quote gets a whole-quote flag; routing itself is unchanged.
    stale = replace(snapshot, exported_at=now - timedelta(hours=37))
    for r in run(drafts, stale, rules, now):
        out = r.to_output()
        if out["status"] == "duplicate":
            continue
        assert {"line": None, "reason": "reporting data is 37.0h old (limit 36h); confirm prices"} \
            in out["specialist_review_flags"]
        assert out["approver_id"] == baseline[out["draft_id"]]["approver_id"]
