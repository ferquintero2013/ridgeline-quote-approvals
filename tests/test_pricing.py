from datetime import timedelta
from decimal import Decimal

import pytest

from app.flags import Flag
from app.pricing import price_quote
from tests.conftest import make_draft

# Expected values worked out by hand from the data pack (and checked by a review agent).
EXPECTED = {
    "DQ-24101": ("435.23", "8.00"),
    "DQ-24102": ("132.46", "18.00"),
    "DQ-24103": ("728.80", "26.22"),
    "DQ-24104": ("2191.00", "30.00"),
    "DQ-24105": ("471.20", "5.00"),
    "DQ-24106": ("47652.00", "5.00"),
    "DQ-24107": ("456.54", "15.38"),
    "DQ-24108": ("1517.40", "10.00"),
    "DQ-24109": ("1409.86", "18.36"),
    "DQ-24110": ("132.46", "18.00"),
}


@pytest.mark.parametrize("draft_id", sorted(EXPECTED))
def test_sample_drafts_net_total_and_effective_discount(draft_id, drafts, snapshot, now):
    q = price_quote(drafts[draft_id], snapshot, now)
    net, disc = EXPECTED[draft_id]
    assert q.net_total_rounded == Decimal(net)
    assert q.effective_discount_pct_rounded == Decimal(disc)


def test_contract_price_stacks_with_proposed_discount(drafts, snapshot, now):
    # DQ-24103 proposes 22%, but contract prices on lines 1 and 4 push the
    # effective discount past 25% - the reason routing must use effective discount.
    q = price_quote(drafts["DQ-24103"], snapshot, now)
    sources = {ln.line: ln.price_source for ln in q.lines}
    assert sources[1] == "contract" and sources[4] == "contract"
    assert sources[2] == "list"
    assert q.proposed_discount_pct == Decimal("22")
    assert q.effective_discount_pct > 25


def test_expired_contract_uses_list_price_and_flags(drafts, snapshot, now):
    q = price_quote(drafts["DQ-24107"], snapshot, now)
    line1 = q.lines[0]
    assert line1.price_source == "list"
    assert line1.unit_price == snapshot.products["RL171482"].list_price
    assert Flag(1, "contract price expired 2025-12-31; list price used") in q.flags


def test_contract_valid_on_its_last_day(snapshot, now):
    # C1003 / RL159429 contract runs to 2026-12-31; on that date it still applies.
    last_day = now.replace(month=12, day=31)
    q = price_quote(make_draft([("RL159429", 1, 0.97, "BX")], customer_id="C1003"),
                    snapshot, last_day)
    assert q.lines[0].price_source == "contract"
    q = price_quote(make_draft([("RL159429", 1, 0.97, "BX")], customer_id="C1003"),
                    snapshot, last_day + timedelta(days=1))
    assert q.lines[0].price_source == "list"
    assert any("expired" in f.reason for f in q.flags)


def test_rounding_happens_only_at_the_end(drafts, snapshot, now):
    # Rounding each discounted unit price to cents first would drift the total
    # (and could tip a quote across a threshold); we round once, at the end.
    q = price_quote(drafts["DQ-24101"], snapshot, now)
    factor = 1 - q.proposed_discount_pct / 100
    unit_rounded_first = sum(
        (ln.unit_price * factor).quantize(Decimal("0.01")) * ln.quantity for ln in q.lines)
    assert q.net_total_rounded == Decimal("435.23")
    assert unit_rounded_first != q.net_total_rounded


def test_fresh_export_is_not_flagged(drafts, snapshot, now):
    q = price_quote(drafts["DQ-24101"], snapshot, now)
    assert q.flags == []


def test_stale_export_is_flagged_for_the_whole_quote(drafts, snapshot, now):
    exactly_36h = snapshot.exported_at + timedelta(hours=36)
    assert price_quote(drafts["DQ-24101"], snapshot, exactly_36h).flags == []  # "older than", not "at"
    later = exactly_36h + timedelta(minutes=1)
    flags = price_quote(drafts["DQ-24101"], snapshot, later).flags
    assert len(flags) == 1 and flags[0].line is None and "reporting data" in flags[0].reason


def test_export_age_limit_is_configurable(drafts, snapshot, now):
    flags = price_quote(drafts["DQ-24101"], snapshot, now, export_max_age_hours=24).flags
    assert [f.line for f in flags] == [None]


def test_discontinued_part_is_flagged_but_priced(snapshot, now):
    q = price_quote(make_draft([("RL150432", 2)]), snapshot, now)
    assert q.lines[0].priced
    assert Flag(1, "part RL150432 is discontinued, replaced by RL120374") in q.flags


def test_unknown_part_is_flagged_and_left_out_of_totals(snapshot, now):
    q = price_quote(make_draft([("RL104165", 10), ("RL000000", 5)]), snapshot, now)
    assert not q.lines[1].priced
    assert q.list_total == snapshot.products["RL104165"].list_price * 10
    assert any(f.line == 2 and "not found in reporting database" in f.reason for f in q.flags)


def test_unit_mismatch_is_flagged(snapshot, now):
    q = price_quote(make_draft([("RL104165", 10, 0.97, "BX")]), snapshot, now)
    assert any("differs from catalog unit EA" in f.reason for f in q.flags)


def test_unknown_customer_gets_list_prices_and_a_flag(snapshot, now):
    q = price_quote(make_draft([("RL104165", 10)], customer_id="C9999"), snapshot, now)
    assert q.lines[0].price_source == "list"
    assert any(f.line is None and "C9999" in f.reason for f in q.flags)


def test_price_snapshot_records_what_was_priced(drafts, snapshot, now):
    snap = price_quote(drafts["DQ-24103"], snapshot, now).price_snapshot()
    assert snap["net_total"] == "728.80"
    assert snap["lines"][0] == {"line": 1, "part_number": "RL178907", "quantity": 12,
                                "unit_price": "9.53", "price_source": "contract"}
