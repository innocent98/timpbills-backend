"""Broadcast notifications (spec 2026-12-14): compose, preview, test, submit and
cancel. Approval uses the existing ``/admin/approvals`` endpoints."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import (
    get_db,
    require_admin,
    require_admin_csrf,
    require_permission,
    require_step_up,
)
from app.core.limiter import limiter, per_user_or_ip
from app.db.models.admin_user import AdminUser
from app.integrations.push.factory import select_push_client
from app.services import broadcast_rules as rules
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.broadcast_audience import reach
from app.services.broadcast_rules import BroadcastError
from app.services.broadcast_service import STATUSES, BroadcastService
from app.utils.responses import success

router = APIRouter(prefix="/admin/broadcasts", tags=["admin-broadcasts"])

_WRITE = [Depends(require_admin), Depends(require_admin_csrf)]
Manager = Annotated[AdminUser, Depends(require_permission("broadcasts.manage"))]
Db = Annotated[Session, Depends(get_db)]
BroadcastType = Literal["announcement", "promotion"]


class CreateBroadcast(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: BroadcastType
    title: str = Field(max_length=500)
    body: str = Field(max_length=2000)
    destination: str | None = Field(default=None, max_length=32)
    scheduled_at: datetime | None = None


class UpdateBroadcast(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: BroadcastType | None = None
    title: str | None = Field(default=None, max_length=500)
    body: str | None = Field(default=None, max_length=2000)
    destination: str | None = Field(default=None, max_length=32)
    scheduled_at: datetime | None = None


class Reason(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=500)


def _rid(request: Request):
    return getattr(request.state, "request_id", None)


def _raise(exc: BroadcastError | AdminApprovalError):
    detail: dict = {"code": exc.code, "message": exc.message}
    if exc.details:
        detail["details"] = exc.details
    raise HTTPException(status_code=exc.status, detail=detail) from exc


def _one(db: Session, admin: AdminUser, request: Request, broadcast_id: UUID):
    service = BroadcastService(db)
    data = service.serialize_many([service.get(broadcast_id)], admin, with_reach=True)[0]
    return success(data, request_id=_rid(request))


@router.get("/meta", response_model=None)
async def broadcast_meta(request: Request, admin: Manager):
    """The console's limits and choices, so it never hard codes them."""
    return success(
        {
            "destinations": [{"code": c, "label": v} for c, v in rules.DESTINATIONS.items()],
            "title_max": rules.TITLE_MAX,
            "body_max": rules.BODY_MAX,
            "promotion_window": {
                "start_hour": rules.PROMO_START_HOUR,
                "end_hour": rules.PROMO_END_HOUR,
                "timezone": rules.LAGOS.key,
            },
            "promotions_per_week": rules.PROMOTIONS_PER_WEEK,
        },
        request_id=_rid(request),
    )


@router.get("/reach", response_model=None)
async def broadcast_reach(
    request: Request, admin: Manager, db: Db, type: Annotated[BroadcastType, Query()]
):
    return success(reach(db, type, now=datetime.now(UTC)), request_id=_rid(request))


@router.get("", response_model=None)
async def list_broadcasts(
    request: Request,
    admin: Manager,
    db: Db,
    status: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    if status is not None and status not in STATUSES:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_STATUS",
                "message": f"status must be one of {', '.join(STATUSES)}",
            },
        )
    service = BroadcastService(db)
    rows, total = service.list_page(status=status, limit=limit, offset=offset)
    return success(
        {
            "items": service.serialize_many(rows, admin),
            "total": total,
            "limit": limit,
            "offset": offset,
        },
        request_id=_rid(request),
    )


@router.post("", response_model=None, status_code=201, dependencies=_WRITE)
async def create_broadcast(body: CreateBroadcast, request: Request, admin: Manager, db: Db):
    try:
        broadcast = BroadcastService(db).create(
            actor=admin, fields=body.model_dump(), request=request
        )
    except BroadcastError as exc:
        _raise(exc)
    return _one(db, admin, request, broadcast.id)


@router.get("/{broadcast_id}", response_model=None)
async def get_broadcast(broadcast_id: UUID, request: Request, admin: Manager, db: Db):
    try:
        return _one(db, admin, request, broadcast_id)
    except BroadcastError as exc:
        _raise(exc)


@router.patch("/{broadcast_id}", response_model=None, dependencies=_WRITE)
async def update_broadcast(
    broadcast_id: UUID, body: UpdateBroadcast, request: Request, admin: Manager, db: Db
):
    changes = body.model_dump(exclude_unset=True)
    for name in ("type", "title", "body"):
        if changes.get(name, "") is None:
            del changes[name]
    try:
        BroadcastService(db).update(
            actor=admin, broadcast_id=broadcast_id, changes=changes, request=request
        )
    except BroadcastError as exc:
        _raise(exc)
    return _one(db, admin, request, broadcast_id)


@router.post("/{broadcast_id}/test", response_model=None, dependencies=_WRITE)
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def test_broadcast(broadcast_id: UUID, request: Request, admin: Manager, db: Db):
    try:
        result = await BroadcastService(db).send_test(
            actor=admin, broadcast_id=broadcast_id, push=select_push_client(), request=request
        )
    except BroadcastError as exc:
        _raise(exc)
    return success(result, request_id=_rid(request))


@router.post("/{broadcast_id}/submit", response_model=None, dependencies=_WRITE)
async def submit_broadcast(
    broadcast_id: UUID,
    body: Reason,
    request: Request,
    admin: Manager,
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Db,
):
    try:
        BroadcastService(db).get(broadcast_id)
        AdminApprovalService.request(
            db,
            actor=admin,
            action_type="broadcast.send",
            payload={"broadcast_id": str(broadcast_id)},
            reason=body.reason,
            request=request,
        )
    except (BroadcastError, AdminApprovalError) as exc:
        db.rollback()
        _raise(exc)
    return _one(db, admin, request, broadcast_id)


@router.post("/{broadcast_id}/cancel", response_model=None, dependencies=_WRITE)
async def cancel_broadcast(
    broadcast_id: UUID, body: Reason, request: Request, admin: Manager, db: Db
):
    try:
        BroadcastService(db).cancel(
            actor=admin, broadcast_id=broadcast_id, reason=body.reason, request=request
        )
    except (BroadcastError, AdminApprovalError) as exc:
        db.rollback()
        _raise(exc)
    return _one(db, admin, request, broadcast_id)
