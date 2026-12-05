"""Read-only access to the nightly reporting-database export (data/reporting_db/).

The export comes from SAP once a night. This module only ever opens the files for
reading: the service must not write to SAP or to the reporting database.
"""
from __future__ import annotations

import csv
import json
import threading
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from app.clock import hours_between, parse_timestamp


@dataclass(frozen=True)
class Product:
    part_number: str
    description: str
    category: str
    unit: str
    list_price: Decimal
    status: str
    replaced_by: str | None
    primary_warehouse: str

    @property
    def is_active(self) -> bool:
        return self.status == "active"


@dataclass(frozen=True)
class Customer:
    customer_id: str
    name: str
    region: str
    pricing_tier: str


@dataclass(frozen=True)
class ContractPrice:
    customer_id: str
    part_number: str
    contract_price: Decimal
    valid_from: date
    valid_to: date

    def is_valid_on(self, day: date) -> bool:
        return self.valid_from <= day <= self.valid_to  # inclusive at both ends (rule 3)


@dataclass(frozen=True)
class Approver:
    approver_id: str
    name: str
    role: str
    region: str
    backup_approver_id: str | None
    out_of_office_from: date | None
    out_of_office_to: date | None

    def is_out_of_office(self, day: date) -> bool:
        if self.out_of_office_from is None:
            return False
        end = self.out_of_office_to or self.out_of_office_from
        return self.out_of_office_from <= day <= end  # inclusive


@dataclass(frozen=True)
class ReportingSnapshot:
    products: dict[str, Product]
    customers: dict[str, Customer]
    contract_prices: dict[tuple[str, str], list[ContractPrice]]
    approvers: dict[str, Approver]
    exported_at: datetime
    source_dir: Path = field(compare=False)

    def contracts_for(self, customer_id: str, part_number: str) -> list[ContractPrice]:
        return self.contract_prices.get((customer_id, part_number), [])

    def age_hours(self, now: datetime) -> float:
        return hours_between(self.exported_at, now)


class SnapshotProvider:
    """Serves the latest export, reloading when a new nightly export lands
    (export_metadata.json changes). A broken export keeps the last good one."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self._lock = threading.Lock()
        self._mtime = self._metadata_mtime()
        self._snapshot = load_snapshot(self.directory)
        self.last_error: str | None = None

    def _metadata_mtime(self) -> int:
        return (self.directory / "export_metadata.json").stat().st_mtime_ns

    def get(self) -> ReportingSnapshot:
        with self._lock:
            try:
                mtime = self._metadata_mtime()
                if mtime != self._mtime:
                    self._snapshot = load_snapshot(self.directory)
                    self._mtime = mtime
                    self.last_error = None
            except (OSError, ValueError, KeyError) as exc:
                self.last_error = f"reporting export reload failed: {exc}"
            return self._snapshot


def _blank_to_none(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


def _optional_date(value: str | None) -> date | None:
    value = _blank_to_none(value)
    return date.fromisoformat(value) if value else None


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def load_snapshot(directory: Path) -> ReportingSnapshot:
    directory = Path(directory)

    products = {
        r["part_number"]: Product(
            part_number=r["part_number"],
            description=r["description"],
            category=r["category"],
            unit=r["unit"],
            list_price=Decimal(r["list_price"]),
            status=r["status"],
            replaced_by=_blank_to_none(r.get("replaced_by")),
            primary_warehouse=r["primary_warehouse"],
        )
        for r in _read_csv(directory / "products.csv")
    }

    customers = {
        r["customer_id"]: Customer(
            customer_id=r["customer_id"],
            name=r["name"],
            region=r["region"],
            pricing_tier=r["pricing_tier"],
        )
        for r in _read_csv(directory / "customers.csv")
    }

    contract_prices: dict[tuple[str, str], list[ContractPrice]] = {}
    for r in _read_csv(directory / "contract_prices.csv"):
        cp = ContractPrice(
            customer_id=r["customer_id"],
            part_number=r["part_number"],
            contract_price=Decimal(r["contract_price"]),
            valid_from=date.fromisoformat(r["valid_from"]),
            valid_to=date.fromisoformat(r["valid_to"]),
        )
        contract_prices.setdefault((cp.customer_id, cp.part_number), []).append(cp)

    approvers = {
        r["approver_id"]: Approver(
            approver_id=r["approver_id"],
            name=r["name"],
            role=r["role"],
            region=r["region"],
            backup_approver_id=_blank_to_none(r.get("backup_approver_id")),
            out_of_office_from=_optional_date(r.get("out_of_office_from")),
            out_of_office_to=_optional_date(r.get("out_of_office_to")),
        )
        for r in _read_csv(directory / "approvers.csv")
    }

    with (directory / "export_metadata.json").open("r", encoding="utf-8") as fh:
        metadata = json.load(fh)

    return ReportingSnapshot(
        products=products,
        customers=customers,
        contract_prices=contract_prices,
        approvers=approvers,
        exported_at=parse_timestamp(metadata["exported_at"]),
        source_dir=directory,
    )
