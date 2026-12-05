"""Draft -> priced -> stock-checked -> flagged -> duplicate check -> routed.

Stock is fetched once for every part in the batch, so a dead stock API costs one
retry budget for the whole run, not one per quote. Drafts are evaluated in
`created_at` order (so "earlier draft" means earlier), and results come back in input order.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Iterable

from app.clock import parse_timestamp
from app.duplicates import find_duplicate
from app.flags import Flag, sort_flags
from app.pricing import PricedQuote, price_quote
from app.reporting import ReportingSnapshot
from app.routing import Routing, Rules, confidence_flags, route
from app.stock_checks import StockNote, assess_stock
from app.stock_client import StockClient, StockResult


@dataclass
class QuoteResult:
    draft: dict
    priced: PricedQuote
    duplicate_of: str | None = None
    routing: Routing | None = None
    stock_flags: list[Flag] = field(default_factory=list)
    confidence_flags: list[Flag] = field(default_factory=list)
    stock_notes: list[StockNote] = field(default_factory=list)

    @property
    def draft_id(self) -> str:
        return self.draft["draft_id"]

    @property
    def status(self) -> str:
        if self.duplicate_of:
            return "duplicate"
        return self.routing.status

    @property
    def approver_id(self) -> str | None:
        return None if self.duplicate_of or self.routing is None else self.routing.approver_id

    @property
    def flags(self) -> list[Flag]:
        if self.duplicate_of:
            return []  # no approval request is created for a duplicate
        return sort_flags(self.priced.flags + self.stock_flags + self.confidence_flags
                          + (self.routing.flags if self.routing else []))

    def to_output(self) -> dict:
        """One entry of outputs/routing_results.json (Deliverable 1)."""
        return {
            "draft_id": self.draft_id,
            "status": self.status,
            "net_total": self.priced.net_total_rounded,
            "effective_discount_pct": self.priced.effective_discount_pct_rounded,
            "approver_id": self.approver_id,
            "specialist_review_flags": [f.to_dict() for f in self.flags],
            "duplicate_of": self.duplicate_of,
        }

    def detail(self) -> dict:
        """Everything a reviewer needs to see (stored with the quote, served by the API)."""
        return {
            "lines": [
                {
                    "line": ln.line,
                    "part_number": ln.part_number,
                    "quantity": ln.quantity,
                    "unit": ln.unit,
                    "list_price": _s(ln.list_price),
                    "unit_price": _s(ln.unit_price),
                    "price_source": ln.price_source,
                    "net_extended": _s(ln.net_extended.quantize(Decimal("0.01"))) if ln.priced else None,
                }
                for ln in self.priced.lines
            ],
            "proposed_discount_pct": _s(self.priced.proposed_discount_pct),
            "list_total": _s(self.priced.list_total.quantize(Decimal("0.01"))),
            "stock_notes": [n.to_dict() for n in self.stock_notes],
            "routing": self.routing.to_dict() if self.routing else None,
            # Kept apart so a reprice can replace exactly these and keep the rest.
            "pricing_flags": [f.to_dict() for f in self.priced.flags],
            "routing_flags": [f.to_dict() for f in self.routing.flags] if self.routing else [],
        }


def _s(value) -> str | None:
    return None if value is None else str(value)


class Pipeline:
    def __init__(self, snapshot: ReportingSnapshot, rules: Rules, stock_client: StockClient):
        self.snapshot = snapshot
        self.rules = rules
        self.stock_client = stock_client

    def process(self, drafts: list[dict], now: datetime,
                earlier_originals: Iterable[dict] = ()) -> tuple[list[QuoteResult], StockResult]:
        """`earlier_originals`: non-duplicate drafts already stored, for duplicate detection."""
        rules = self.rules
        parts = [ln["part_number"] for d in drafts for ln in d["lines"]]
        stock = self.stock_client.get_stock(parts) if parts else StockResult()

        originals = list(earlier_originals)
        results: list[QuoteResult | None] = [None] * len(drafts)
        order = sorted(range(len(drafts)), key=lambda i: parse_timestamp(drafts[i]["created_at"]))

        for i in order:
            draft = drafts[i]
            priced = price_quote(draft, self.snapshot, now,
                                 export_max_age_hours=rules.export_max_age_hours)
            duplicate_of = find_duplicate(draft, originals, rules.duplicate_window_hours)
            if duplicate_of:
                results[i] = QuoteResult(draft=draft, priced=priced, duplicate_of=duplicate_of)
                continue
            stock_flags, notes = assess_stock(draft["lines"], stock, now,
                                              max_age_hours=rules.stock_max_age_hours)
            results[i] = QuoteResult(
                draft=draft,
                priced=priced,
                routing=route(priced, draft, self.snapshot, rules, now),
                stock_flags=stock_flags,
                confidence_flags=confidence_flags(draft, rules.low_confidence_threshold),
                stock_notes=notes,
            )
            originals.append(draft)

        return results, stock


# -- output file ----------------------------------------------------------------------

_NUM = "\u0000num:"


def dumps_results(entries: list[dict]) -> str:
    """JSON with money/percentages written as numbers with exactly 2 decimals (47652.00)."""
    def encode(obj):
        if isinstance(obj, Decimal):
            return f"{_NUM}{obj:.2f}"
        raise TypeError(f"not JSON serializable: {type(obj).__name__}")

    text = json.dumps(entries, indent=2, default=encode)
    return re.sub(r'"\\u0000num:(-?\d+\.\d{2})"', r"\1", text)


def jsonable(entries: list[dict]) -> list[dict]:
    """Same structure with Decimals as floats (for API responses)."""
    return json.loads(dumps_results(entries))
