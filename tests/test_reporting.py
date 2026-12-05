from datetime import date
from decimal import Decimal

from app.reporting import load_snapshot
from tests.conftest import DATA


def test_loads_every_table(snapshot):
    assert len(snapshot.products) == 200
    assert len(snapshot.customers) == 10
    assert sum(len(v) for v in snapshot.contract_prices.values()) == 128
    assert set(snapshot.approvers) == {"U01", "U02", "U03", "U04", "U05", "S01", "S02", "S03"}
    assert snapshot.products["RL104165"].list_price == Decimal("9.30")


def test_export_age_at_processing_time_is_31_5_hours(snapshot, now):
    assert snapshot.age_hours(now) == 31.5


def test_out_of_office_is_inclusive(snapshot):
    tom = snapshot.approvers["U02"]  # out 2026-10-12 .. 2026-10-16
    assert not tom.is_out_of_office(date(2026, 10, 11))
    assert tom.is_out_of_office(date(2026, 10, 12))
    assert tom.is_out_of_office(date(2026, 10, 16))
    assert not tom.is_out_of_office(date(2026, 10, 17))
    assert not snapshot.approvers["U01"].is_out_of_office(date(2026, 10, 12))


def test_blank_backup_is_none(snapshot):
    assert snapshot.approvers["U05"].backup_approver_id is None
    assert snapshot.approvers["U02"].backup_approver_id == "U04"


def test_discontinued_product_keeps_replacement(snapshot):
    p = snapshot.products["RL150432"]
    assert not p.is_active and p.replaced_by == "RL120374"


def test_loading_never_modifies_the_export():
    files = sorted((DATA / "reporting_db").iterdir())
    before = {f.name: (f.stat().st_mtime_ns, f.read_bytes()) for f in files}
    load_snapshot(DATA / "reporting_db")
    after = {f.name: (f.stat().st_mtime_ns, f.read_bytes()) for f in files}
    assert before == after
