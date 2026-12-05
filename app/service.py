"""Quote workflow: processing drafts, listing quotes, approve / reject (Part 2.3, 3.3).

Three human steps (policy rule 1, a specialist gives the final approval on every quote):

    pending_specialist_review --approve--> pending_approver         (approver_required)
    pending_specialist_review --approve--> approved                 (specialist_only: review = release)
    pending_approver          --approve--> pending_specialist_release
    pending_specialist_release --approve--> approved                (ready to send)
    any pending step          --reject---> rejected

Who may act:
- specialist review and release: any user with the specialist role (the step is
  assigned to the preparer or their backup, but specialists work as a pool)
- approver step: only the routed approver (backup already applied)

Rule 2 ("never change a price without a person approving it"): before the final
release, the quote is repriced against the current reporting export. If any price
changed, nothing is released; the quote is rerouted and goes back to specialist review.
"""
from __future__ import annotations

from datetime import datetime
from typing import Callable

from app.audit import SYSTEM_ACTOR
from app.auth import ForbiddenError
from app.flags import Flag, sort_flags
from app.models import validate_drafts
from app.pipeline import Pipeline, QuoteResult
from app.pricing import price_quote
from app.reporting import Approver, SnapshotProvider
from app.routing import RulesProvider, route
from app.stock_client import RetryPolicy, StockClient
from app.store import (APPROVED, OPEN_STATUSES, PENDING_APPROVER, PENDING_RELEASE, PENDING_REVIEW,
                       REJECTED, ConflictError, Store)

EDIT_NOT_IMPLEMENTED = (
    "Editing a quote is stubbed. In production an edit (lines, quantities, discount) would: "
    "1) record every changed field with before/after values in the audit log, "
    "2) reprice the quote from the reporting database and re-check stock, "
    "3) re-run routing with the current rules (the approver may change), "
    "4) supersede any approvals already given and send the quote back to specialist review, "
    "5) bump the quote version so stale approvals are rejected with 409."
)

STEP_FOR_STATUS = {
    PENDING_REVIEW: "specialist_review",
    PENDING_APPROVER: "approver",
    PENDING_RELEASE: "specialist_release",
}


class InvalidActionError(ValueError):
    """400: the request itself is invalid (e.g. reject without a reason)."""


class QuoteService:
    def __init__(self, store: Store, snapshots: SnapshotProvider, rules: RulesProvider,
                 stock_client_factory: Callable[[RetryPolicy], StockClient],
                 clock: Callable[[], datetime]):
        self.store = store
        self.snapshots = snapshots
        self.rules = rules
        self.stock_client_factory = stock_client_factory
        self.clock = clock

    # -- processing -----------------------------------------------------------------

    def process(self, raw_drafts: list[dict]) -> list[QuoteResult]:
        drafts = validate_drafts(raw_drafts)
        rules, snapshot, now = self.rules.get(), self.snapshots.get(), self.clock()
        with self.stock_client_factory(rules.retry) as client:
            results, stock = Pipeline(snapshot, rules, client).process(
                drafts, now, earlier_originals=self.store.original_drafts())
        for result in results:
            self.store.save_result(result, rules_version=rules.version, evaluated_as_of=now.isoformat(),
                                   stock_attempts=stock.attempts, stock_errors=stock.errors)
        return results

    # -- reads ----------------------------------------------------------------------

    def can_act(self, user: Approver, quote: dict) -> bool:
        status = quote["status"]
        if status in (PENDING_REVIEW, PENDING_RELEASE):
            return user.role == self.rules.get().specialist_role
        if status == PENDING_APPROVER:
            return user.approver_id == quote["approver_id"]
        return False

    def waiting_on(self, quote: dict) -> str | None:
        """Who the current step is assigned to (None: any specialist / nobody)."""
        status = quote["status"]
        if status == PENDING_REVIEW:
            return quote["specialist_id"]
        if status == PENDING_APPROVER:
            return quote["approver_id"]
        return None

    def list_quotes(self, status: str | None = None, actionable_by: Approver | None = None) -> list[dict]:
        quotes = self.store.list(status)
        if actionable_by is not None:
            quotes = [q for q in quotes if self.can_act(actionable_by, q)]
        return quotes

    def get(self, draft_id: str) -> dict:
        return self.store.get(draft_id)

    def audit_log(self, draft_id: str) -> list[dict]:
        self.store.get(draft_id)  # 404 if unknown
        return self.store.audit_log(draft_id)

    # -- actions --------------------------------------------------------------------

    def _open_quote_for(self, draft_id: str, user: Approver) -> dict:
        quote = self.store.get(draft_id)
        if quote["status"] not in OPEN_STATUSES:
            raise ConflictError(f"quote {draft_id} is {quote['status']}; no action pending")
        if not self.can_act(user, quote):
            if quote["status"] == PENDING_APPROVER:
                raise ForbiddenError(f"only the routed approver {quote['approver_id']} can approve this step")
            raise ForbiddenError(f"step {STEP_FOR_STATUS[quote['status']]} needs a quote specialist")
        return quote

    def approve(self, draft_id: str, user: Approver, comment: str | None = None) -> dict:
        quote = self._open_quote_for(draft_id, user)
        status, actor = quote["status"], user.approver_id

        if status == PENDING_REVIEW and quote["routing_status"] == "approver_required":
            return self.store.transition(quote, new_status=PENDING_APPROVER, actor=actor,
                                         action="specialist_reviewed", step="specialist_review",
                                         decision="approved", comment=comment)
        if status == PENDING_APPROVER:
            return self.store.transition(quote, new_status=PENDING_RELEASE, actor=actor,
                                         action="approver_approved", step="approver",
                                         decision="approved", comment=comment)

        # Final release by a specialist (specialist_only review, or the release step).
        step = STEP_FOR_STATUS[status]
        repriced = self._reprice_if_changed(quote, actor, step)
        if repriced is not None:
            return repriced
        return self.store.transition(
            quote, new_status=APPROVED, actor=actor, action="released", step=step, decision="approved",
            comment=comment, details={"note": "human-approved; ready to send (sending is stubbed)"})

    def reject(self, draft_id: str, user: Approver, comment: str | None) -> dict:
        if not comment or not comment.strip():
            raise InvalidActionError("a reason (comment) is required to reject a quote")
        quote = self._open_quote_for(draft_id, user)
        return self.store.transition(quote, new_status=REJECTED, actor=user.approver_id,
                                     action="rejected", step=STEP_FOR_STATUS[quote["status"]],
                                     decision="rejected", comment=comment.strip())

    def edit(self, draft_id: str, user: Approver, changes: dict) -> None:
        self.store.get(draft_id)  # 404 first
        raise NotImplementedError(EDIT_NOT_IMPLEMENTED)

    # -- rule 2: reprice before release --------------------------------------------------

    def _reprice_if_changed(self, quote: dict, actor: str, step: str) -> dict | None:
        rules, snapshot, now = self.rules.get(), self.snapshots.get(), self.clock()
        priced = price_quote(quote["draft"], snapshot, now, export_max_age_hours=rules.export_max_age_hours)
        new_snapshot = priced.price_snapshot()
        if new_snapshot == quote["price_snapshot"]:
            return None

        routing = route(priced, quote["draft"], snapshot, rules, now)
        detail = quote["detail"]
        old_replaced = {(f["line"], f["reason"]) for f in detail["pricing_flags"] + detail["routing_flags"]}
        kept = [Flag(f["line"], f["reason"]) for f in quote["flags"] if (f["line"], f["reason"]) not in old_replaced]
        flags = sort_flags(kept + priced.flags + routing.flags)
        detail = {**detail, "routing": routing.to_dict(),
                  "pricing_flags": [f.to_dict() for f in priced.flags],
                  "routing_flags": [f.to_dict() for f in routing.flags]}

        steps = [("specialist_review", routing.specialist_id)]
        if routing.status == "approver_required":
            steps += [("approver", routing.approver_id), ("specialist_release", None)]
        return self.store.transition(
            quote, new_status=PENDING_REVIEW, actor=SYSTEM_ACTOR, action="repriced_before_release",
            step=step, decision="superseded",
            comment=f"prices changed since routing; release by {actor} blocked, quote rerouted for review",
            updates={
                "net_total": str(priced.net_total_rounded),
                "effective_discount_pct": str(priced.effective_discount_pct_rounded),
                "routing_status": routing.status,
                "tier": routing.tier,
                "approver_id": routing.approver_id,
                "specialist_id": routing.specialist_id,
                "price_snapshot": new_snapshot,
                "flags": [f.to_dict() for f in flags],
                "detail": detail,
                "rules_version": rules.version,
            },
            reset_steps=steps,
        )
