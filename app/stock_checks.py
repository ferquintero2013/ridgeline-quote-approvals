"""Turn stock readings into specialist flags and notes (approval policy rules 9 and 10).

Flags (the specialist must act before the quote moves on):
- stock unavailable after retries (the API never answered); whole quote when no line could be checked
- part not found in the stock API (rule 9)
- out of stock in all warehouses (rule 9)
- stock reading older than the limit, 24h by default (rule 10)

Notes (information only, not flags; rule 9 doesn't cover them):
- quantity above the total stock across warehouses
- no single warehouse can fill the line (split shipment)
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.clock import hours_between
from app.flags import Flag
from app.stock_client import StockResult

DEFAULT_STOCK_MAX_AGE_HOURS = 24
UNAVAILABLE_REASON = "stock unavailable after retries"


@dataclass(frozen=True)
class StockNote:
    line: int
    note: str

    def to_dict(self) -> dict:
        return {"line": self.line, "note": self.note}


def assess_stock(lines: list[dict], stock: StockResult, now: datetime, *,
                 max_age_hours: float = DEFAULT_STOCK_MAX_AGE_HOURS) -> tuple[list[Flag], list[StockNote]]:
    flags: list[Flag] = []
    notes: list[StockNote] = []

    unavailable_lines = [ln for ln in lines if ln["part_number"] in stock.unavailable]
    if lines and len(unavailable_lines) == len(lines):
        flags.append(Flag(None, UNAVAILABLE_REASON))
    else:
        flags += [Flag(ln["line"], UNAVAILABLE_REASON) for ln in unavailable_lines]

    for ln in lines:
        line_no, part, qty = ln["line"], ln["part_number"], int(ln["quantity"])
        if part in stock.unavailable:
            continue
        if part in stock.not_found:
            flags.append(Flag(line_no, f"part {part} not found in stock API"))
            continue
        reading = stock.readings.get(part)
        if reading is None:  # defensive: the client puts every part in exactly one bucket
            flags.append(Flag(line_no, UNAVAILABLE_REASON))
            continue

        age = hours_between(reading.as_of, now)
        if age > max_age_hours:
            flags.append(Flag(line_no, f"stock reading is {age:.1f}h old (as of "
                                       f"{reading.as_of.isoformat()}); confirm availability"))

        if reading.total == 0:
            flags.append(Flag(line_no, "out of stock in all warehouses"))
            continue

        if qty > reading.total:
            notes.append(StockNote(line_no, f"quantity {qty} exceeds total stock {reading.total}"))
        else:
            best = reading.best_warehouse
            if best and qty > best[1]:
                notes.append(StockNote(
                    line_no, f"no single warehouse can fill {qty} (largest: {best[0]} {best[1]}); "
                             f"split shipment from {reading.total} total"))

    return flags, notes
