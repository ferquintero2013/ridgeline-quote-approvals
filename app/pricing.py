"""Pricing from the reporting database (approval policy rules 2-6 and 10).

- Line price = the customer's contract price when one is valid today, else list price (rule 3).
- An expired contract falls back to list price and is flagged (rule 4).
- The draft's proposed discount is applied on top of the line price (rule 5).
- Effective discount = 1 - net total / total at list price (rule 6). Routing uses this,
  not the proposed discount, because contract prices stack with it.
- A reporting export older than the configured limit is flagged (rule 10).

Prices are never changed silently (rule 2): every fallback is flagged for the specialist,
and `price_snapshot()` records exactly what was priced so a later reprice can be compared.

Money uses Decimal and is rounded only at the end, so line-level rounding never moves a
quote across an approval threshold.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from app.clock import business_date
from app.flags import Flag, sort_flags
from app.reporting import ContractPrice, ReportingSnapshot

CENT = Decimal("0.01")
HUNDRED = Decimal("100")
DEFAULT_EXPORT_MAX_AGE_HOURS = 36


def round_money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass
class PricedLine:
    line: int
    part_number: str
    quantity: int
    unit: str
    list_price: Decimal | None  # None when the part is not in the reporting database
    unit_price: Decimal | None  # contract or list price, before the proposed discount
    price_source: str | None  # "contract" | "list" | None
    list_extended: Decimal = Decimal("0")
    net_extended: Decimal = Decimal("0")  # after the proposed discount, unrounded
    flags: list[Flag] = field(default_factory=list)

    @property
    def priced(self) -> bool:
        return self.unit_price is not None


@dataclass
class PricedQuote:
    draft_id: str
    customer_id: str
    proposed_discount_pct: Decimal
    lines: list[PricedLine]
    list_total: Decimal  # unrounded
    net_total: Decimal  # unrounded
    quote_flags: list[Flag]

    @property
    def effective_discount(self) -> Decimal:
        """Fraction (0.1838 = 18.38%), unrounded: compare thresholds against this."""
        if self.list_total == 0:
            return Decimal("0")
        return 1 - self.net_total / self.list_total

    @property
    def effective_discount_pct(self) -> Decimal:
        """Unrounded percentage (18.38 = 18.38%)."""
        return self.effective_discount * HUNDRED

    @property
    def net_total_rounded(self) -> Decimal:
        return round_money(self.net_total)

    @property
    def effective_discount_pct_rounded(self) -> Decimal:
        return self.effective_discount_pct.quantize(CENT, rounding=ROUND_HALF_UP)

    @property
    def flags(self) -> list[Flag]:
        return sort_flags(self.quote_flags + [f for ln in self.lines for f in ln.flags])

    def price_snapshot(self) -> dict:
        """What was priced, so a reprice before release can detect changes (rule 2)."""
        return {
            "proposed_discount_pct": str(self.proposed_discount_pct),
            "lines": [
                {
                    "line": ln.line,
                    "part_number": ln.part_number,
                    "quantity": ln.quantity,
                    "unit_price": None if ln.unit_price is None else str(ln.unit_price),
                    "price_source": ln.price_source,
                }
                for ln in self.lines
            ],
            "net_total": str(self.net_total_rounded),
            "effective_discount_pct": str(self.effective_discount_pct_rounded),
        }


def _pick_contract(
    contracts: list[ContractPrice], today
) -> tuple[ContractPrice | None, list[ContractPrice], list[ContractPrice], list[ContractPrice]]:
    valid = [c for c in contracts if c.is_valid_on(today)]
    expired = [c for c in contracts if c.valid_to < today]
    future = [c for c in contracts if c.valid_from > today]
    # If several are valid (overlapping rows), take the most recently started one.
    chosen = max(valid, key=lambda c: c.valid_from) if valid else None
    return chosen, valid, expired, future


def price_line(raw_line: dict, customer_id: str, discount_factor: Decimal,
               snapshot: ReportingSnapshot, today) -> PricedLine:
    line_no = raw_line["line"]
    part = raw_line["part_number"]
    qty = int(raw_line["quantity"])
    unit = raw_line.get("unit", "")
    product = snapshot.products.get(part)

    if product is None:
        return PricedLine(
            line=line_no, part_number=part, quantity=qty, unit=unit,
            list_price=None, unit_price=None, price_source=None,
            flags=[Flag(line_no, f"part {part} not found in reporting database; line cannot be priced")],
        )

    flags: list[Flag] = []
    if not product.is_active:
        replacement = f", replaced by {product.replaced_by}" if product.replaced_by else ""
        flags.append(Flag(line_no, f"part {part} is {product.status}{replacement}"))
    if unit and unit != product.unit:
        flags.append(Flag(line_no, f"unit {unit} differs from catalog unit {product.unit}"))

    chosen, valid, expired, future = _pick_contract(snapshot.contracts_for(customer_id, part), today)
    if chosen is not None:
        unit_price, source = chosen.contract_price, "contract"
        if len(valid) > 1:
            flags.append(Flag(line_no, "several valid contract prices; most recent one used"))
    else:
        unit_price, source = product.list_price, "list"
        if expired:
            last = max(expired, key=lambda c: c.valid_to)
            flags.append(Flag(line_no, f"contract price expired {last.valid_to.isoformat()}; list price used"))
        elif future:
            first = min(future, key=lambda c: c.valid_from)
            flags.append(Flag(line_no, f"contract price starts {first.valid_from.isoformat()}; list price used"))

    return PricedLine(
        line=line_no, part_number=part, quantity=qty, unit=unit,
        list_price=product.list_price, unit_price=unit_price, price_source=source,
        list_extended=product.list_price * qty,
        net_extended=unit_price * qty * discount_factor,
        flags=flags,
    )


def price_quote(draft: dict, snapshot: ReportingSnapshot, now: datetime, *,
                export_max_age_hours: float = DEFAULT_EXPORT_MAX_AGE_HOURS) -> PricedQuote:
    today = business_date(now)
    customer_id = draft["customer_id"]
    proposed = Decimal(str(draft.get("proposed_discount_pct") or 0))
    discount_factor = 1 - proposed / HUNDRED

    quote_flags: list[Flag] = []
    if customer_id not in snapshot.customers:
        quote_flags.append(Flag(None, f"customer {customer_id} not found in reporting database; list prices used"))

    age = snapshot.age_hours(now)
    if age > export_max_age_hours:
        quote_flags.append(Flag(
            None, f"reporting data is {age:.1f}h old (limit {export_max_age_hours:g}h); confirm prices"))

    lines = [price_line(ln, customer_id, discount_factor, snapshot, today) for ln in draft["lines"]]
    priced = [ln for ln in lines if ln.priced]

    return PricedQuote(
        draft_id=draft["draft_id"],
        customer_id=customer_id,
        proposed_discount_pct=proposed,
        lines=lines,
        list_total=sum((ln.list_extended for ln in priced), Decimal("0")),
        net_total=sum((ln.net_extended for ln in priced), Decimal("0")),
        quote_flags=quote_flags,
    )
