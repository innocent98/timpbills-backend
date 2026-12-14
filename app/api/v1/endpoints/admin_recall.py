"""Erroneous transfer recall (AML Task 9).

Reading and light case work (status, contacting the recipient) sit with the
reports permissions. Holding money and deciding need ``recall.decide`` and a
fresh second factor. No route here moves money: a forced reversal only creates
a request that a second person approves on ``/admin/approvals``.
"""

from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.orm import Session

from app.api.deps import (
    get_anchor_money_service,
    get_db,
    require_admin,
    require_admin_csrf,
    require_permission,
    require_step_up,
)
from app.db.models._enums import RecallResolution, TransferReportStatus
from app.db.models.admin_user import AdminUser
from app.db.models.transfer_report import TransferReport
from app.services import recall_service
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.admin_permissions import has_permission
from app.services.admin_service import AdminService
from app.services.anchor_money_service import AnchorMoneyService, _LockBusy, _LockUnavailable
from app.services.recall_eligibility import find_transfer
from app.services.wallet_hold_service import WalletHoldError, hold_dict, notify_user
from app.utils.responses import success

router = APIRouter(prefix="/admin", tags=["admin-recall"])

_WRITE_DEPS = [Depends(require_admin), Depends(require_admin_csrf)]
_BASE = "/transfer-reports/{report_id}"

Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]


class StatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["investigating", "awaiting_recipient"]
    assigned_to: UUID | None = None
    case_id: UUID | None = None
    note: str | None = Field(default=None, max_length=1000)


class HoldRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    note: Note
    expires_in_days: int = Field(default=14, ge=1, le=90)
    # The admin states they checked this was not meant for the recipient.
    confirmed_unintended_recipient: Literal[True]


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resolution_code: RecallResolution
    note: Note
    # Forced reversal only; defaults to the disputed or transfer amount.
    amount: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    # ``returned_by_recipient`` only.
    return_reference: str | None = Field(default=None, max_length=64)


def _rid(request: Request):
    return getattr(request.state, "request_id", None)


def _http(exc: AdminApprovalError | WalletHoldError) -> HTTPException:
    detail: dict = {"code": exc.code, "message": exc.message}
    if exc.details:
        detail["details"] = exc.details
    return HTTPException(status_code=exc.status, detail=detail)


def _item(db: Session, report: TransferReport, admin: AdminUser) -> dict:
    return AdminService(db=db).transfer_report_items(
        [report], show_recall=has_permission(admin.role, "recall.decide")
    )[0]


@router.get(_BASE, response_model=None)
async def get_transfer_report(
    report_id: str,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("reports.view"))],
    db: Annotated[Session, Depends(get_db)],
    money: Annotated[AnchorMoneyService, Depends(get_anchor_money_service)],
):
    try:
        report = recall_service.get_report(db, report_id)
        data = recall_service.detail(db, money, _item(db, report, admin), report, admin)
    except AdminApprovalError as exc:
        raise _http(exc) from exc
    return success(data, request_id=_rid(request))


@router.post(f"{_BASE}/status", response_model=None, dependencies=_WRITE_DEPS)
async def set_report_status(
    report_id: str,
    body: StatusRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("reports.resolve"))],
    db: Annotated[Session, Depends(get_db)],
):
    try:
        report = recall_service.set_status(
            db,
            actor=admin,
            report_id=report_id,
            status=TransferReportStatus(body.status),
            assigned_to=body.assigned_to,
            case_id=body.case_id,
            note=body.note,
            request=request,
        )
    except AdminApprovalError as exc:
        db.rollback()
        raise _http(exc) from exc
    return success(_item(db, report, admin), request_id=_rid(request))


@router.post(f"{_BASE}/contact-recipient", response_model=None, dependencies=_WRITE_DEPS)
async def contact_report_recipient(
    report_id: str,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("reports.resolve"))],
    db: Annotated[Session, Depends(get_db)],
):
    try:
        report = recall_service.contact_recipient(
            db, actor=admin, report_id=report_id, request=request
        )
    except AdminApprovalError as exc:
        db.rollback()
        raise _http(exc) from exc
    return success(_item(db, report, admin), request_id=_rid(request))


@router.post(f"{_BASE}/hold", response_model=None, dependencies=_WRITE_DEPS)
async def hold_reported_money(
    report_id: str,
    body: HoldRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("recall.decide"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
    money: Annotated[AnchorMoneyService, Depends(get_anchor_money_service)],
):
    # Both permissions: deciding recalls and holding funds.
    if not has_permission(admin.role, "funds.hold"):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "ADMIN_FORBIDDEN",
                "message": "Your role does not allow this action",
                "details": {"permission": "funds.hold"},
            },
        )
    try:
        report = recall_service.get_report(db, report_id)
        recipient_id = find_transfer(db, report).recipient_id
        if recipient_id is None:
            # No recipient to lock; the service says why it cannot be held.
            report, hold = recall_service.place_hold(
                db, **_hold_args(admin, report_id, body, request)
            )
        else:
            async with money.money_lock(recipient_id):
                report, hold = recall_service.place_hold(
                    db, **_hold_args(admin, report_id, body, request)
                )
    except (AdminApprovalError, WalletHoldError) as exc:
        db.rollback()
        raise _http(exc) from exc
    except _LockBusy:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "PAYMENT_IN_PROGRESS",
                "message": "A payment by this user is in progress. Try again in a moment.",
            },
        ) from None
    except _LockUnavailable:
        raise HTTPException(
            status_code=503,
            detail={"code": "HOLD_UNAVAILABLE", "message": "Try again in a moment."},
        ) from None
    if hold.notify:
        notify_user(db, hold.user_id, "funds_on_hold")
    return success({**_item(db, report, admin), "hold": hold_dict(hold)}, request_id=_rid(request))


def _hold_args(admin: AdminUser, report_id: str, body: HoldRequest, request: Request) -> dict:
    return {
        "request": request,
        "actor": admin,
        "report_id": report_id,
        "amount": body.amount,
        "note": body.note,
        "expires_in_days": body.expires_in_days,
    }


@router.post(f"{_BASE}/decision", response_model=None, dependencies=_WRITE_DEPS)
async def decide_transfer_report(
    report_id: str,
    body: DecisionRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("recall.decide"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
    money: Annotated[AnchorMoneyService, Depends(get_anchor_money_service)],
):
    try:
        kind, result = recall_service.decide(
            db,
            money,
            actor=admin,
            report_id=report_id,
            code=body.resolution_code,
            note=body.note,
            amount=body.amount,
            return_reference=body.return_reference,
            request=request,
        )
    except (AdminApprovalError, WalletHoldError) as exc:
        db.rollback()
        raise _http(exc) from exc
    if kind == "approval":
        return JSONResponse(
            status_code=202,
            content=success(
                AdminApprovalService.serialize(db, result, admin), request_id=_rid(request)
            ),
        )
    return success(_item(db, result, admin), request_id=_rid(request))
