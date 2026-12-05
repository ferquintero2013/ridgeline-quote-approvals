"""Approval rules (config/approval_rules.yaml) and routing (approval policy rules 1, 7, 8).

- Tiers are evaluated top to bottom against the *effective* discount and net total
  (unrounded); the first match wins.
- Approvers are found by role (and customer region where the tier says so) in the
  reporting export, then out-of-office approvers are replaced by their backup, following
  the chain. A backup with less authority is never used, a loop is detected, and an
  approver who is out with no usable backup stays assigned with a flag (escalation),
  so the quote is never routed down.
- The specialist step goes to the draft's `prepared_by`, with the same backup rules.
- Low-confidence extraction lines are flagged for the specialist (rule 8).
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Callable

import yaml

from app.clock import business_date
from app.flags import Flag
from app.pricing import PricedQuote
from app.reporting import ReportingSnapshot
from app.stock_client import RetryPolicy

log = logging.getLogger(__name__)

CONDITIONS: dict[str, Callable[[Decimal, Decimal, Decimal], bool]] = {
    "effective_discount_pct_over": lambda pct, net, v: pct > v,
    "effective_discount_pct_at_least": lambda pct, net, v: pct >= v,
    "net_total_over": lambda pct, net, v: net > v,
    "net_total_at_least": lambda pct, net, v: net >= v,
}


class RulesError(ValueError):
    pass


@dataclass(frozen=True)
class Tier:
    name: str
    approver_role: str | None
    match_customer_region: bool
    conditions: tuple[tuple[str, Decimal], ...]

    def matches(self, discount_pct: Decimal, net_total: Decimal) -> bool:
        if not self.conditions:
            return True  # catch-all
        return any(CONDITIONS[kind](discount_pct, net_total, value) for kind, value in self.conditions)


@dataclass(frozen=True)
class Rules:
    version: str
    low_confidence_threshold: Decimal
    stock_max_age_hours: float
    export_max_age_hours: float
    duplicate_window_hours: float
    retry: RetryPolicy
    specialist_role: str
    authority_rank: dict[str, int]
    tiers: tuple[Tier, ...]

    def tier_for(self, discount_pct: Decimal, net_total: Decimal) -> Tier:
        return next(t for t in self.tiers if t.matches(discount_pct, net_total))


def parse_rules(raw: dict) -> Rules:
    try:
        tiers = []
        for t in raw["approval_tiers"]:
            conditions = []
            for cond in t.get("when_any") or []:
                (kind, value), = cond.items()
                if kind not in CONDITIONS:
                    raise RulesError(f"tier {t['name']}: unknown condition {kind!r}")
                conditions.append((kind, Decimal(str(value))))
            tiers.append(Tier(
                name=t["name"],
                approver_role=t.get("approver_role"),
                match_customer_region=bool(t.get("match_customer_region", False)),
                conditions=tuple(conditions),
            ))
        if not tiers or tiers[-1].conditions:
            raise RulesError("the last approval tier must have no conditions (catch-all)")
        flags, stock = raw.get("flags", {}), raw.get("stock_api", {})
        defaults = RetryPolicy()
        return Rules(
            version=str(raw.get("version", "unversioned")),
            low_confidence_threshold=Decimal(str(flags.get("low_confidence_threshold", "0.85"))),
            stock_max_age_hours=float(flags.get("stock_max_age_hours", 24)),
            export_max_age_hours=float(flags.get("export_max_age_hours", 36)),
            duplicate_window_hours=float(raw.get("duplicates", {}).get("window_hours", 24)),
            retry=RetryPolicy(
                timeout_seconds=float(stock.get("timeout_seconds", defaults.timeout_seconds)),
                max_attempts=int(stock.get("max_attempts", defaults.max_attempts)),
                backoff_base_seconds=float(stock.get("backoff_base_seconds", defaults.backoff_base_seconds)),
                backoff_max_seconds=float(stock.get("backoff_max_seconds", defaults.backoff_max_seconds)),
                max_total_wait_seconds=float(stock.get("max_total_wait_seconds", defaults.max_total_wait_seconds)),
            ),
            specialist_role=raw.get("specialist_role", "quote_specialist"),
            authority_rank={str(k): int(v) for k, v in (raw.get("authority_rank") or {}).items()},
            tiers=tuple(tiers),
        )
    except RulesError:
        raise
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise RulesError(f"invalid approval rules: {exc!r}") from exc


def load_rules(path: Path) -> Rules:
    with Path(path).open("r", encoding="utf-8") as fh:
        return parse_rules(yaml.safe_load(fh))


class RulesProvider:
    """Serves the current rules and reloads them when the file changes.

    A broken edit is logged and ignored: the last good rules stay in force.
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._mtime = self.path.stat().st_mtime_ns
        self._rules = load_rules(self.path)
        self.last_error: str | None = None

    def get(self) -> Rules:
        with self._lock:
            try:
                mtime = self.path.stat().st_mtime_ns
            except OSError as exc:
                self.last_error = f"rules file unreadable: {exc}"
                return self._rules
            if mtime != self._mtime:
                self._mtime = mtime
                try:
                    self._rules = load_rules(self.path)
                    self.last_error = None
                    log.info("approval rules reloaded: version %s", self._rules.version)
                except (RulesError, OSError, yaml.YAMLError) as exc:
                    self.last_error = str(exc)
                    log.error("approval rules change rejected, keeping version %s: %s",
                              self._rules.version, exc)
            return self._rules


# -- routing ------------------------------------------------------------------------

@dataclass
class Routing:
    tier: str
    required_role: str | None
    required_approver_id: str | None  # before backups
    approver_id: str | None  # after backups: who acts
    approver_chain: list[str] = field(default_factory=list)
    specialist_id: str | None = None
    specialist_chain: list[str] = field(default_factory=list)
    flags: list[Flag] = field(default_factory=list)

    @property
    def status(self) -> str:
        return "approver_required" if self.required_role else "specialist_only"

    def to_dict(self) -> dict:
        return {
            "tier": self.tier,
            "required_role": self.required_role,
            "required_approver_id": self.required_approver_id,
            "approver_id": self.approver_id,
            "approver_chain": self.approver_chain,
            "specialist_id": self.specialist_id,
            "specialist_chain": self.specialist_chain,
        }


def confidence_flags(draft: dict, threshold: Decimal) -> list[Flag]:
    flags = []
    for ln in draft["lines"]:
        conf = ln.get("extraction_confidence")
        if conf is None:
            flags.append(Flag(ln["line"], "extraction confidence missing"))
        elif Decimal(str(conf)) < threshold:
            flags.append(Flag(ln["line"], f"extraction confidence {conf:.2f}"))
    return flags


def find_approver(role: str, region: str | None, snapshot: ReportingSnapshot,
                  match_region: bool) -> str | None:
    candidates = [a for a in snapshot.approvers.values() if a.role == role]
    if match_region:
        exact = [a for a in candidates if region and a.region == region]
        candidates = exact or [a for a in candidates if a.region == "ALL"]
    return min((a.approver_id for a in candidates), default=None)


def resolve_available(approver_id: str, snapshot: ReportingSnapshot, today,
                      authority_rank: dict[str, int]) -> tuple[str, list[str], list[Flag]]:
    """Follow backups while the assignee is out of office. Returns (assignee, chain, flags)."""
    current = snapshot.approvers[approver_id]
    required_rank = authority_rank.get(current.role, 0)
    chain, flags = [approver_id], []
    while current.is_out_of_office(today):
        away = (f"{current.approver_id} out of office "
                f"{current.out_of_office_from}..{current.out_of_office_to or current.out_of_office_from}")
        backup_id = current.backup_approver_id
        if backup_id is None:
            flags.append(Flag(None, f"approver {away} and no backup configured; escalate"))
            break
        if backup_id in chain:
            flags.append(Flag(None, f"approver {away}; backup chain loops at {backup_id}; escalate"))
            break
        backup = snapshot.approvers.get(backup_id)
        if backup is None:
            flags.append(Flag(None, f"approver {away}; backup {backup_id} not in approver list; escalate"))
            break
        if authority_rank.get(backup.role, 0) < required_rank:
            flags.append(Flag(None, f"approver {away}; backup {backup_id} ({backup.role}) lacks "
                                    f"authority; escalate"))
            break
        chain.append(backup_id)
        current = backup
    return current.approver_id, chain, flags


def route(priced: PricedQuote, draft: dict, snapshot: ReportingSnapshot, rules: Rules,
          now: datetime) -> Routing:
    today = business_date(now)
    tier = rules.tier_for(priced.effective_discount_pct, priced.net_total)
    flags: list[Flag] = []

    # Specialist step: the preparer, or their backup if out.
    specialist_id, specialist_chain = None, []
    prepared_by = draft.get("prepared_by")
    preparer = snapshot.approvers.get(prepared_by) if prepared_by else None
    if preparer is not None and preparer.role == rules.specialist_role:
        specialist_id, specialist_chain, sflags = resolve_available(
            preparer.approver_id, snapshot, today, rules.authority_rank)
        flags += sflags
    # Otherwise any specialist may pick it up (specialist_id stays None).

    routing = Routing(tier=tier.name, required_role=tier.approver_role, required_approver_id=None,
                      approver_id=None, specialist_id=specialist_id,
                      specialist_chain=specialist_chain, flags=flags)
    if tier.approver_role is None:
        return routing

    customer = snapshot.customers.get(priced.customer_id)
    region = customer.region if customer else None
    required = find_approver(tier.approver_role, region, snapshot, tier.match_customer_region)
    if required is None:
        where = f" for region {region}" if tier.match_customer_region else ""
        routing.flags.append(Flag(None, f"no {tier.approver_role} configured{where}; assign manually"))
        return routing

    approver_id, chain, aflags = resolve_available(required, snapshot, today, rules.authority_rank)
    routing.required_approver_id = required
    routing.approver_id = approver_id
    routing.approver_chain = chain
    routing.flags += aflags
    return routing
