"""Approval rules: one test per tier, boundaries, backup approvers, low confidence."""
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from app.pricing import PricedQuote, price_quote
from app.routing import confidence_flags, route
from tests.conftest import make_draft


def priced(list_total, net_total, customer_id="C1002"):
    """A priced quote with exact totals, for boundary tests."""
    return PricedQuote(draft_id="DQ-T", customer_id=customer_id, proposed_discount_pct=Decimal("0"),
                       lines=[], list_total=Decimal(str(list_total)), net_total=Decimal(str(net_total)),
                       quote_flags=[])


def route_sample(draft_id, drafts, snapshot, rules, now):
    d = drafts[draft_id]
    return route(price_quote(d, snapshot, now), d, snapshot, rules, now)


def with_approver(snapshot, approver_id, **changes):
    approvers = dict(snapshot.approvers)
    approvers[approver_id] = replace(approvers[approver_id], **changes)
    return replace(snapshot, approvers=approvers)


OUT_TODAY = dict(out_of_office_from=date(2026, 10, 12), out_of_office_to=date(2026, 10, 12))


# -- one test per tier (sample drafts) ----------------------------------------------

def test_tier_specialist_only(drafts, snapshot, rules, now):
    r = route_sample("DQ-24101", drafts, snapshot, rules, now)  # 8%, $435
    assert r.status == "specialist_only" and r.tier == "specialist_only"
    assert r.approver_id is None and r.required_role is None


def test_tier_regional_manager_by_discount(drafts, snapshot, rules, now):
    r = route_sample("DQ-24102", drafts, snapshot, rules, now)  # 18%, West
    assert r.status == "approver_required" and r.tier == "regional_manager"
    assert r.approver_id == "U01"


def test_tier_regional_manager_by_net_total(drafts, snapshot, rules, now):
    r = route_sample("DQ-24106", drafts, snapshot, rules, now)  # 5% but $47,652, Central
    assert r.tier == "regional_manager" and r.required_approver_id == "U02"


def test_tier_vp(drafts, snapshot, rules, now):
    r = route_sample("DQ-24104", drafts, snapshot, rules, now)  # 30%
    assert r.tier == "vp_sales" and r.approver_id == "U05"


def test_effective_not_proposed_discount_decides(drafts, snapshot, rules, now):
    # DQ-24103 proposes 22% (would be regional) but contract prices stack to 26.22%.
    assert drafts["DQ-24103"]["proposed_discount_pct"] == 22
    assert route_sample("DQ-24103", drafts, snapshot, rules, now).approver_id == "U05"
    # DQ-24107 proposes 12% (would be specialist only) but lands at 15.38%.
    assert route_sample("DQ-24107", drafts, snapshot, rules, now).approver_id == "U01"


def test_regional_manager_follows_customer_region(drafts, snapshot, rules, now):
    east = make_draft([("RL104165", 10)], customer_id="C1006", discount=20)  # East
    r = route(price_quote(east, snapshot, now), east, snapshot, rules, now)
    assert r.approver_id == "U03"


# -- boundaries ---------------------------------------------------------------------

@pytest.mark.parametrize("list_total, net_total, tier", [
    (1000, "850.00", "specialist_only"),        # exactly 15% is "15% or less"
    (1000, "849.99", "regional_manager"),       # 15.001%
    ("25000.00", "25000.00", "regional_manager"),  # exactly $25,000 is "$25,000 or more"
    ("24999.99", "24999.99", "specialist_only"),
    (1000, "750.00", "regional_manager"),       # exactly 25% is "up to 25%"
    (1000, "749.99", "vp_sales"),               # 25.001%
    (200000, 140000, "vp_sales"),               # big and deep: VP wins over regional
])
def test_tier_boundaries(list_total, net_total, tier, snapshot, rules, now):
    draft = make_draft([("RL104165", 1)])
    assert route(priced(list_total, net_total), draft, snapshot, rules, now).tier == tier


def test_boundary_uses_unrounded_discount(snapshot, rules, now):
    # 15.004% shows as 15.00 after rounding, but it is over 15%.
    q = priced(1000, "849.96")
    assert q.effective_discount_pct_rounded == Decimal("15.00")
    assert route(q, make_draft([("RL104165", 1)]), snapshot, rules, now).tier == "regional_manager"


# -- backup approvers ---------------------------------------------------------------

def test_backup_approver_when_manager_out(drafts, snapshot, rules, now):
    r = route_sample("DQ-24109", drafts, snapshot, rules, now)  # Central, U02 out 10-12..10-16
    assert r.required_approver_id == "U02"
    assert r.approver_id == "U04"
    assert r.approver_chain == ["U02", "U04"]
    assert r.flags == []


def test_manager_back_in_office_is_used(drafts, snapshot, rules, now):
    back = with_approver(snapshot, "U02", out_of_office_from=None, out_of_office_to=None)
    r = route_sample("DQ-24109", drafts, back, rules, now)
    assert r.approver_id == "U02" and r.approver_chain == ["U02"]


def test_backup_chain_when_backup_also_out(drafts, snapshot, rules, now):
    snap = with_approver(snapshot, "U04", **OUT_TODAY)
    r = route_sample("DQ-24109", drafts, snap, rules, now)
    assert r.approver_chain == ["U02", "U04", "U05"] and r.approver_id == "U05"


def test_vp_out_with_no_backup_stays_assigned_and_is_flagged(drafts, snapshot, rules, now):
    snap = with_approver(snapshot, "U05", **OUT_TODAY)
    r = route_sample("DQ-24104", drafts, snap, rules, now)
    assert r.approver_id == "U05"  # never routed down to someone less senior
    assert len(r.flags) == 1 and r.flags[0].line is None
    assert "no backup configured" in r.flags[0].reason


def test_backup_with_less_authority_is_not_used(drafts, snapshot, rules, now):
    snap = with_approver(snapshot, "U05", backup_approver_id="U01", **OUT_TODAY)
    r = route_sample("DQ-24104", drafts, snap, rules, now)
    assert r.approver_id == "U05"
    assert "lacks authority" in r.flags[0].reason


def test_backup_loop_is_detected(drafts, snapshot, rules, now):
    snap = with_approver(snapshot, "U04", backup_approver_id="U02", **OUT_TODAY)
    r = route_sample("DQ-24109", drafts, snap, rules, now)  # U02 -> U04 -> U02
    assert r.approver_id == "U04"
    assert "loops" in r.flags[0].reason


def test_specialist_step_goes_to_preparer_or_backup(drafts, snapshot, rules, now):
    assert route_sample("DQ-24101", drafts, snapshot, rules, now).specialist_id == "S01"
    snap = with_approver(snapshot, "S01", **OUT_TODAY)
    r = route_sample("DQ-24101", drafts, snap, rules, now)
    assert r.specialist_id == "S02" and r.specialist_chain == ["S01", "S02"]


def test_unknown_preparer_leaves_specialist_pool(snapshot, rules, now):
    d = make_draft([("RL104165", 1)], prepared_by="X99")
    assert route(price_quote(d, snapshot, now), d, snapshot, rules, now).specialist_id is None


# -- low confidence (rule 8) ----------------------------------------------------------

def test_low_confidence_lines_are_flagged(drafts, rules):
    assert [(f.line, f.reason) for f in confidence_flags(drafts["DQ-24105"], rules.low_confidence_threshold)] \
        == [(3, "extraction confidence 0.62")]
    assert [f.line for f in confidence_flags(drafts["DQ-24109"], rules.low_confidence_threshold)] == [3]


def test_confidence_threshold_is_strictly_below(rules):
    d = make_draft([("RL1", 1, 0.85), ("RL2", 1, 0.8499), ("RL3", 1, 0.88)])
    assert [f.line for f in confidence_flags(d, rules.low_confidence_threshold)] == [2]
