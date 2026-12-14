"""Two-person approval inbox (AML plan Task 4).

``GET /admin/approvals`` lists requests (``?self_approved=true`` is the break-glass
report line), ``POST /admin/approvals`` asks for an action that has no endpoint of
its own, and approve/reject decide. Approving executes the frozen payload on the
server; the console never sends the action again.
"""
import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import (
    get_admin_session_store,
    get_anchor_money_service,
    get_bill_service,
    get_db,
    require_admin,
    require_admin_csrf,
    require_permission,
    require_step_up,
)
from app.db.models.admin_user import AdminUser
from app.services import recall_reversal
from app.services.admin_approval_actions import DIRECT_ACTIONS
from app.services.admin_approval_service import (
    AdminApprovalError,
    AdminApprovalService,
    ExecContext,
)
from app.services.admin_session_store import AdminSessionStore
from app.services.anchor_money_service import AnchorMoneyService
from app.services.bill_service import BillService
from app.utils.responses import success

router = APIRouter(prefix="/admin", tags=["admin-approvals"])
_log = logging.getLogger(__name__)
_STATUSES = ("pending", "approved", "rejected", "expired", "executed")


def _raise(exc: AdminApprovalError):
    detail: dict = {"code": exc.code, "message": exc.message}
    if exc.details:
        detail["details"] = exc.details
    raise HTTPException(status_code=exc.status, detail=detail) from exc


def _rid(request: Request):
    return getattr(request.state, "request_id", None)


class CreateApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_type: str = Field(max_length=64)
    payload: dict
    reason: str = Field(min_length=3, max_length=500)


class ApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=500)
    # Approve your own request (super admin only, written reason, flagged red).
    break_glass: bool = False


class RejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=500)


def _page(db: Session, admin: AdminUser, request: Request, **filters):
    rows, total = AdminApprovalService.list(db, **filters)
    return success(
        {
            "items": [AdminApprovalService.serialize(db, a, admin) for a in rows],
            "total": total,
            "limit": filters["limit"],
            "offset": filters["offset"],
        },
        request_id=_rid(request),
    )


@router.get("/approvals", response_model=None)
async def list_approvals(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("approvals.view"))],
    db: Annotated[Session, Depends(get_db)],
    status: Annotated[str | None, Query()] = None,
    self_approved: Annotated[bool | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    if status is not None and status not in _STATUSES:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_STATUS", "message": f"status must be one of {', '.join(_STATUSES)}"},
        )
    return _page(db, admin, request, status=status, self_approved=self_approved,
                 limit=limit, offset=offset)


@router.get("/approvals/mine", response_model=None)
async def list_my_approvals(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("approvals.view_own"))],
    db: Annotated[Session, Depends(get_db)],
    status: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    if status is not None and status not in _STATUSES:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_STATUS", "message": f"status must be one of {', '.join(_STATUSES)}"},
        )
    return _page(db, admin, request, status=status, requested_by=admin.id, limit=limit, offset=offset)


@router.get("/approvals/{approval_id}", response_model=None)
async def get_approval(
    approval_id: UUID,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("approvals.view"))],
    db: Annotated[Session, Depends(get_db)],
):
    try:
        approval = AdminApprovalService.get(db, approval_id)
    except AdminApprovalError as exc:
        _raise(exc)
    return success(AdminApprovalService.serialize(db, approval, admin), request_id=_rid(request))


@router.post(
    "/approvals", response_model=None, status_code=201,
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def create_approval(
    body: CreateApprovalRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("approvals.view"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
):
    if body.action_type not in DIRECT_ACTIONS:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "APPROVAL_UNKNOWN_ACTION",
                "message": f"action_type must be one of {', '.join(sorted(DIRECT_ACTIONS))}",
            },
        )
    try:
        approval = AdminApprovalService.request(
            db, actor=admin, action_type=body.action_type, payload=body.payload,
            reason=body.reason, request=request,
        )
    except AdminApprovalError as exc:
        _raise(exc)
    return success(AdminApprovalService.serialize(db, approval, admin), request_id=_rid(request))


@router.post(
    "/approvals/{approval_id}/approve", response_model=None,
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def approve_approval(
    approval_id: UUID,
    body: ApproveRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("approvals.view"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
    bill_svc: Annotated[BillService, Depends(get_bill_service)],
    store: Annotated[AdminSessionStore, Depends(get_admin_session_store)],
    money: Annotated[AnchorMoneyService, Depends(get_anchor_money_service)],
):
    extra: dict = {}
    try:
        pending = AdminApprovalService.get(db, approval_id)
        if pending.action_type == recall_reversal.ACTION:
            # Money leaves a customer's account: the recipient's money lock is
            # taken before approving and held while the transfer is sent.
            approval, extra = await recall_reversal.approve_and_send(
                db, money, approver=admin, approval=pending, reason=body.reason,
                break_glass=body.break_glass, request=request,
            )
        else:
            approval = AdminApprovalService.approve(
                db, approver=admin, approval_id=approval_id, reason=body.reason,
                break_glass=body.break_glass,
                ctx=ExecContext(request=request, bill_svc=bill_svc),
            )
    except AdminApprovalError as exc:
        _raise(exc)
    if approval.action_type == "admin.reset_2fa":
        # The reset is committed; end the admin's sessions now so nobody stays
        # signed in on the old factor. A Redis failure here must not hide that the
        # reset happened, so it is reported rather than raised.
        try:
            await store.revoke_all(approval.payload["admin_id"])
            extra["sessions_revoked"] = True
        except Exception:  # noqa: BLE001
            _log.exception("revoke_all failed after 2FA reset approval %s", approval.id)
            extra["sessions_revoked"] = False
    return success(
        {**AdminApprovalService.serialize(db, approval, admin), **extra}, request_id=_rid(request)
    )


@router.post(
    "/approvals/{approval_id}/reject", response_model=None,
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def reject_approval(
    approval_id: UUID,
    body: RejectRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("approvals.view"))],
    db: Annotated[Session, Depends(get_db)],
):
    try:
        approval = AdminApprovalService.reject(
            db, actor=admin, approval_id=approval_id, reason=body.reason, request=request
        )
    except AdminApprovalError as exc:
        _raise(exc)
    return success(AdminApprovalService.serialize(db, approval, admin), request_id=_rid(request))
