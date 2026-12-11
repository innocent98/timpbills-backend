"""Admin AML routes (AML plan 4.4 to 4.7).

Task 10, the internal watch list and screening results:

* ``GET /admin/aml/watchlist`` lists entries (``aml.work``: compliance and
  super admin only; support and finance never see AML data, tipping off).
* ``POST /admin/aml/watchlist`` and ``POST /admin/aml/watchlist/{id}/remove``
  never change the list directly: they answer **202** with an approval
  request (``watchlist.add`` / ``watchlist.remove``) that a second admin
  approves in the approvals inbox (N8).
* ``GET /admin/aml/screening`` and ``/{id}``: screening evidence.
* ``POST /admin/aml/screening/{id}/resolve``: ``false_positive`` or
  ``confirmed``, with a fresh second factor and an audit row.
"""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import (
    get_db,
    require_admin,
    require_admin_csrf,
    require_permission,
    require_step_up,
)
from app.db.models.admin_user import AdminUser
from app.db.models.screening_result import (
    SCREENING_OUTCOMES,
    SCREENING_RESOLUTIONS,
    ScreeningResult,
)
from app.db.models.watchlist_entry import WATCHLIST_KINDS, WatchlistEntry
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.aml.watchlist_service import (
    ScreeningError,
    entry_dict,
    entry_status,
    resolve_screening,
    result_dict,
)
from app.utils.responses import success

router = APIRouter(prefix="/admin/aml", tags=["admin-aml"])

_WRITE_DEPS = [Depends(require_admin), Depends(require_admin_csrf)]
_PAGE_MAX = 100


def _rid(request: Request):
    return getattr(request.state, "request_id", None)


def _http(exc: AdminApprovalError | ScreeningError) -> HTTPException:
    detail: dict = {"code": exc.code, "message": exc.message}
    if exc.details:
        detail["details"] = exc.details
    return HTTPException(status_code=exc.status, detail=detail)


def _uuid_or_404(raw: str, code: str, message: str) -> UUID:
    try:
        return UUID(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=404, detail={"code": code, "message": message}) from None


def _bad_filter(name: str) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={"code": "INVALID_FILTER", "message": f"Invalid {name}", "details": {"field": name}},
    )


def _approval_202(db: Session, approval, admin: AdminUser, request: Request, response: Response):
    response.status_code = 202
    return success(
        {
            "approval_required": True,
            "approval": AdminApprovalService.serialize(db, approval, admin),
        },
        request_id=_rid(request),
    )


# ── bodies ────────────────────────────────────────────────────────────────


class WatchlistAddRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["name", "account", "phone", "user"]
    value: str = Field(min_length=1, max_length=160)
    list_type: Literal["internal", "sanctions", "pep", "law_enforcement"]
    note: str = Field(min_length=3, max_length=1000)
    subject: str | None = Field(default=None, max_length=160)
    expires_at: datetime | None = None
    reason: str = Field(min_length=3, max_length=1000)


class WatchlistRemoveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=1000)


class ScreeningResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resolution: Literal["false_positive", "confirmed"]
    note: str = Field(min_length=3, max_length=1000)


# ── watch list ────────────────────────────────────────────────────────────


@router.get("/watchlist", response_model=None)
async def list_watchlist(
    request: Request,
    _admin: Annotated[AdminUser, Depends(require_permission("aml.work"))],
    db: Annotated[Session, Depends(get_db)],
    kind: str | None = Query(default=None, max_length=16),
    status: str | None = Query(default=None, max_length=16),
    limit: int = Query(default=50, ge=1, le=_PAGE_MAX),
):
    """Entries newest first. ``status``: ``active|expired|removed``. Values
    are masked (account and phone show the last 4 digits only)."""
    if kind is not None and kind not in WATCHLIST_KINDS:
        raise _bad_filter("kind")
    if status is not None and status not in ("active", "expired", "removed"):
        raise _bad_filter("status")
    now = datetime.now(UTC)
    q = db.query(WatchlistEntry)
    if kind:
        q = q.filter(WatchlistEntry.kind == kind)
    if status == "removed":
        q = q.filter(WatchlistEntry.removed_at.isnot(None))
    elif status is not None:
        q = q.filter(WatchlistEntry.removed_at.is_(None))
    rows = q.order_by(WatchlistEntry.created_at.desc()).limit(limit * 3 if status else limit).all()
    items = [entry_dict(e, now) for e in rows if status is None or entry_status(e, now) == status]
    return success({"items": items[:limit]}, request_id=_rid(request))


@router.post("/watchlist", response_model=None, status_code=202, dependencies=_WRITE_DEPS)
async def request_watchlist_add(
    body: WatchlistAddRequest,
    request: Request,
    response: Response,
    admin: Annotated[AdminUser, Depends(require_permission("aml.rules.request"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Always **202**: asks a second admin to add the entry. The typed
    account number or phone is hashed before the request is stored."""
    payload: dict = {
        "kind": body.kind,
        "value": body.value,
        "list_type": body.list_type,
        "note": body.note,
    }
    if body.subject:
        payload["subject"] = body.subject
    if body.expires_at is not None:
        payload["expires_at"] = body.expires_at.isoformat()
    try:
        approval = AdminApprovalService.request(
            db,
            actor=admin,
            action_type="watchlist.add",
            payload=payload,
            reason=body.reason,
            request=request,
        )
    except AdminApprovalError as exc:
        db.rollback()
        raise _http(exc) from exc
    return _approval_202(db, approval, admin, request, response)


@router.post(
    "/watchlist/{entry_id}/remove", response_model=None, status_code=202, dependencies=_WRITE_DEPS
)
async def request_watchlist_remove(
    entry_id: str,
    body: WatchlistRemoveRequest,
    request: Request,
    response: Response,
    admin: Annotated[AdminUser, Depends(require_permission("aml.rules.request"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Always **202**: asks a second admin to remove the entry."""
    eid = _uuid_or_404(entry_id, "WATCHLIST_ENTRY_NOT_FOUND", "Entry not found")
    try:
        approval = AdminApprovalService.request(
            db,
            actor=admin,
            action_type="watchlist.remove",
            payload={"entry_id": str(eid)},
            reason=body.reason,
            request=request,
        )
    except AdminApprovalError as exc:
        db.rollback()
        raise _http(exc) from exc
    return _approval_202(db, approval, admin, request, response)


# ── screening results ─────────────────────────────────────────────────────


@router.get("/screening", response_model=None)
async def list_screening(
    request: Request,
    _admin: Annotated[AdminUser, Depends(require_permission("aml.work"))],
    db: Annotated[Session, Depends(get_db)],
    user_id: str | None = Query(default=None, max_length=64),
    outcome: str | None = Query(default=None, max_length=8),
    resolution: str | None = Query(default=None, max_length=16),
    limit: int = Query(default=50, ge=1, le=_PAGE_MAX),
):
    """Screening checks newest first; ``resolution=open`` is the work queue."""
    q = db.query(ScreeningResult)
    if user_id:
        try:
            q = q.filter(ScreeningResult.user_id == UUID(user_id))
        except ValueError:
            raise _bad_filter("user_id") from None
    if outcome is not None:
        if outcome not in SCREENING_OUTCOMES:
            raise _bad_filter("outcome")
        q = q.filter(ScreeningResult.outcome == outcome)
    if resolution is not None:
        if resolution not in SCREENING_RESOLUTIONS:
            raise _bad_filter("resolution")
        q = q.filter(ScreeningResult.resolution == resolution)
    rows = q.order_by(ScreeningResult.checked_at.desc()).limit(limit).all()
    open_count = db.query(ScreeningResult).filter(ScreeningResult.resolution == "open").count()
    return success(
        {"items": [result_dict(r) for r in rows], "open_matches": open_count},
        request_id=_rid(request),
    )


@router.get("/screening/{result_id}", response_model=None)
async def get_screening(
    result_id: str,
    request: Request,
    _admin: Annotated[AdminUser, Depends(require_permission("aml.work"))],
    db: Annotated[Session, Depends(get_db)],
):
    rid = _uuid_or_404(result_id, "SCREENING_RESULT_NOT_FOUND", "Screening result not found")
    row = db.get(ScreeningResult, rid)
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "SCREENING_RESULT_NOT_FOUND", "message": "Screening result not found"},
        )
    return success(result_dict(row), request_id=_rid(request))


@router.post("/screening/{result_id}/resolve", response_model=None, dependencies=_WRITE_DEPS)
async def resolve_screening_result(
    result_id: str,
    body: ScreeningResolveRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("aml.work"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
):
    """Resolve an open match. ``false_positive`` on a customer's own match
    lets their payments through again; payments already held stay in the
    holds queue for a release or block."""
    rid = _uuid_or_404(result_id, "SCREENING_RESULT_NOT_FOUND", "Screening result not found")
    try:
        row = resolve_screening(
            db,
            actor=admin,
            result_id=rid,
            resolution=body.resolution,
            note=body.note,
            request=request,
        )
        db.commit()
    except ScreeningError as exc:
        db.rollback()
        raise _http(exc) from exc
    return success(result_dict(row), request_id=_rid(request))
