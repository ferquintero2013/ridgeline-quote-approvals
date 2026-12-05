import json
from datetime import timedelta

from app.clock import parse_timestamp
from app.flags import Flag
from app.stock_checks import assess_stock
from app.stock_client import StockReading, StockResult
from tests.conftest import DATA, make_draft

FIXTURE = json.loads((DATA / "stock_fixture.json").read_text(encoding="utf-8"))


def fixture_result(parts, unavailable=()):
    """What the client returns for `parts` when the API answers from the fixture."""
    result = StockResult(unavailable=set(unavailable))
    for p in parts:
        if p in result.unavailable:
            continue
        if p in FIXTURE:
            item = FIXTURE[p]
            result.readings[p] = StockReading(p, item["warehouses"], parse_timestamp(item["as_of"]))
        else:
            result.not_found.add(p)
    return result


def assess(draft, now, unavailable=()):
    parts = [ln["part_number"] for ln in draft["lines"]]
    return assess_stock(draft["lines"], fixture_result(parts, unavailable), now)


def test_all_good_lines_have_no_flags(drafts, now):
    flags, _ = assess(drafts["DQ-24102"], now)
    assert flags == []


def test_not_found_in_stock_api(drafts, now):
    flags, _ = assess(drafts["DQ-24103"], now)  # line 3: RL120374 (Gen 2 replacement part)
    assert flags == [Flag(3, "part RL120374 not found in stock API")]


def test_out_of_stock_in_all_warehouses(drafts, now):
    flags, _ = assess(drafts["DQ-24108"], now)
    assert flags == [Flag(1, "out of stock in all warehouses")]


def test_stale_reading_over_24h(drafts, now):
    flags, _ = assess(drafts["DQ-24104"], now)  # line 1 reading is from 2026-10-10 08:00
    assert len(flags) == 1 and flags[0].line == 1
    assert flags[0].reason.startswith("stock reading is 49.5h old")


def test_reading_exactly_24h_old_is_not_stale(now):
    as_of = now - timedelta(hours=24)
    stock = StockResult(readings={"RL1": StockReading("RL1", {"DAL": 5}, as_of)})
    flags, _ = assess_stock(make_draft([("RL1", 1)])["lines"], stock, now)
    assert flags == []
    stock.readings["RL1"] = StockReading("RL1", {"DAL": 5}, as_of - timedelta(minutes=1))
    flags, _ = assess_stock(make_draft([("RL1", 1)])["lines"], stock, now)
    assert len(flags) == 1


def test_whole_quote_flag_when_api_is_down(drafts, now):
    draft = drafts["DQ-24101"]
    parts = {ln["part_number"] for ln in draft["lines"]}
    flags, notes = assess(draft, now, unavailable=parts)
    assert flags == [Flag(None, "stock unavailable after retries")]
    assert notes == []


def test_per_line_flag_when_only_some_parts_are_unavailable(drafts, now):
    flags, _ = assess(drafts["DQ-24101"], now, unavailable={"RL134671"})
    assert flags == [Flag(2, "stock unavailable after retries")]


def test_short_single_warehouse_stock_is_a_note_not_a_flag(drafts, now):
    flags, notes = assess(drafts["DQ-24106"], now)
    assert flags == []
    assert [n.line for n in notes] == [1, 2, 3]
    assert "split shipment" in notes[0].note


def test_quantity_above_total_stock_is_a_note(now):
    stock = StockResult(readings={"RL1": StockReading("RL1", {"DAL": 3, "PHX": 2}, now)})
    flags, notes = assess_stock(make_draft([("RL1", 9)])["lines"], stock, now)
    assert flags == [] and notes[0].note == "quantity 9 exceeds total stock 5"


def test_sample_drafts_stock_flags_match_plan(drafts, now):
    expected = {
        "DQ-24101": [], "DQ-24102": [], "DQ-24103": [3], "DQ-24104": [1], "DQ-24105": [],
        "DQ-24106": [], "DQ-24107": [], "DQ-24108": [1], "DQ-24109": [6], "DQ-24110": [],
    }
    for draft_id, lines in expected.items():
        flags, _ = assess(drafts[draft_id], now)
        assert [f.line for f in flags] == lines, draft_id
