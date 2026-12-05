"""HTTP API: review and approve quotes (challenge Part 2.3).

Run:  uvicorn app.main:app --reload
Docs: http://localhost:8000/docs

Every /quotes endpoint needs an `X-User-Id` header (a user from approvers.csv).
"""
from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from app.auth import AuthError, ForbiddenError, identify
from app.clock import current_time
from app.pipeline import jsonable
from app.reporting import Approver, SnapshotProvider
from app.routing import RulesProvider
from app.service import QuoteService, InvalidActionError
from app.settings import Settings, load_settings
from app.stock_client import RetryPolicy, StockClient
from app.store import ConflictError, NotFoundError, Store

log = logging.getLogger(__name__)


class ProcessRequest(BaseModel):
    drafts: list[dict[str, Any]] | None = Field(
        default=None, description="Draft quotes; omit to process data/draft_quotes.json")


class ActionRequest(BaseModel):
    comment: str | None = None


def build_service(settings: Settings, stock_transport: httpx.BaseTransport | None = None) -> QuoteService:
    def stock_client_factory(policy: RetryPolicy) -> StockClient:
        return StockClient(settings.stock_api_url, policy, transport=stock_transport)

    return QuoteService(
        store=Store(settings.database_path),
        snapshots=SnapshotProvider(settings.reporting_db_dir),
        rules=RulesProvider(settings.rules_path),
        stock_client_factory=stock_client_factory,
        clock=lambda: current_time(settings.processing_now),
    )


def quote_summary(service: QuoteService, q: dict) -> dict:
    return {
        "draft_id": q["draft_id"],
        "rfq_id": q["rfq_id"],
        "customer_id": q["customer_id"],
        "status": q["status"],
        "routing_status": q["routing_status"],
        "tier": q["tier"],
        "net_total": float(q["net_total"]),
        "effective_discount_pct": float(q["effective_discount_pct"]),
        "approver_id": q["approver_id"],
        "waiting_on": service.waiting_on(q),
        "flag_count": len(q["flags"]),
        "duplicate_of": q["duplicate_of"],
    }


def quote_detail(service: QuoteService, q: dict) -> dict:
    return {
        **quote_summary(service, q),
        "created_at": q["created_at"],
        "prepared_by": q["prepared_by"],
        "specialist_id": q["specialist_id"],
        "specialist_review_flags": q["flags"],
        "lines": q["detail"]["lines"],
        "proposed_discount_pct": q["detail"]["proposed_discount_pct"],
        "list_total": q["detail"]["list_total"],
        "stock_notes": q["detail"]["stock_notes"],
        "routing": q["detail"]["routing"],
        "steps": q["steps"],
        "rules_version": q["rules_version"],
        "evaluated_as_of": q["evaluated_as_of"],
        "version": q["version"],
    }


def create_app(settings: Settings | None = None, *,
               stock_transport: httpx.BaseTransport | None = None) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.service = build_service(settings, stock_transport)
        yield

    app = FastAPI(title="Ridgeline Quote Approvals", version="0.1.0", lifespan=lifespan)

    # -- error mapping ------------------------------------------------------------------
    @app.exception_handler(AuthError)
    async def _auth(_: Request, exc: AuthError):
        return JSONResponse(status_code=401, content={"detail": str(exc)})

    @app.exception_handler(ForbiddenError)
    async def _forbidden(_: Request, exc: ForbiddenError):
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    @app.exception_handler(NotFoundError)
    async def _not_found(_: Request, exc: NotFoundError):
        return JSONResponse(status_code=404, content={"detail": f"quote {exc} not found"})

    @app.exception_handler(ConflictError)
    async def _conflict(_: Request, exc: ConflictError):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(InvalidActionError)
    async def _invalid(_: Request, exc: InvalidActionError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(ValidationError)
    async def _validation(_: Request, exc: ValidationError):
        return JSONResponse(status_code=422, content={"detail": exc.errors(include_url=False)})

    # -- dependencies -------------------------------------------------------------------
    def service(request: Request) -> QuoteService:
        return request.app.state.service

    def current_user(x_user_id: str | None = Header(default=None),
                     svc: QuoteService = Depends(service)) -> Approver:
        return identify(x_user_id, svc.snapshots.get())

    # -- routes -------------------------------------------------------------------------
    @app.get("/health")
    def health(svc: QuoteService = Depends(service)):
        snapshot, rules = svc.snapshots.get(), svc.rules.get()
        now = svc.clock()
        return {
            "status": "ok",
            "evaluated_as_of": now.isoformat(),
            "reporting_export_at": snapshot.exported_at.isoformat(),
            "reporting_export_age_hours": round(snapshot.age_hours(now), 1),
            "rules_version": rules.version,
            "rules_error": svc.rules.last_error,
        }

    @app.get("/rules")
    def current_rules(svc: QuoteService = Depends(service)):
        r = svc.rules.get()
        return {
            "version": r.version,
            "tiers": [{"name": t.name, "approver_role": t.approver_role,
                       "match_customer_region": t.match_customer_region,
                       "when_any": [{k: float(v)} for k, v in t.conditions]} for t in r.tiers],
            "low_confidence_threshold": float(r.low_confidence_threshold),
            "stock_max_age_hours": r.stock_max_age_hours,
            "export_max_age_hours": r.export_max_age_hours,
            "duplicate_window_hours": r.duplicate_window_hours,
        }

    @app.post("/drafts/process")
    def process_drafts(body: ProcessRequest | None = None, svc: QuoteService = Depends(service)):
        """Ingest draft quotes (called by the extraction service). Idempotent per draft_id."""
        drafts = body.drafts if body and body.drafts is not None else _sample_drafts(settings)
        results = svc.process(drafts)
        return jsonable([r.to_output() for r in results])

    @app.get("/quotes")
    def list_quotes(status: str | None = Query(default=None),
                    actionable: bool = Query(default=False, description="only quotes I can act on now"),
                    user: Approver = Depends(current_user), svc: QuoteService = Depends(service)):
        quotes = svc.list_quotes(status=status, actionable_by=user if actionable else None)
        return [quote_summary(svc, q) for q in quotes]

    @app.get("/quotes/{draft_id}")
    def get_quote(draft_id: str, user: Approver = Depends(current_user), svc: QuoteService = Depends(service)):
        return quote_detail(svc, svc.get(draft_id))

    @app.post("/quotes/{draft_id}/approve")
    def approve(draft_id: str, body: ActionRequest | None = None, user: Approver = Depends(current_user),
                svc: QuoteService = Depends(service)):
        return quote_detail(svc, svc.approve(draft_id, user, body.comment if body else None))

    @app.post("/quotes/{draft_id}/reject")
    def reject(draft_id: str, body: ActionRequest | None = None, user: Approver = Depends(current_user),
               svc: QuoteService = Depends(service)):
        return quote_detail(svc, svc.reject(draft_id, user, body.comment if body else None))

    @app.patch("/quotes/{draft_id}")
    def edit_quote(draft_id: str, changes: dict[str, Any] | None = None,
                   user: Approver = Depends(current_user), svc: QuoteService = Depends(service)):
        try:
            svc.edit(draft_id, user, changes or {})
        except NotImplementedError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc

    @app.get("/quotes/{draft_id}/audit")
    def audit_log(draft_id: str, user: Approver = Depends(current_user), svc: QuoteService = Depends(service)):
        return svc.audit_log(draft_id)

    return app


def _sample_drafts(settings: Settings) -> list[dict]:
    return json.loads(settings.drafts_path.read_text(encoding="utf-8"))["drafts"]


app = create_app()
