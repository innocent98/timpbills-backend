"""Admin control of a user's access (AML plan 4.1, Task 5a).

Restrict and suspend take effect now (stopping harm is never delayed by an
approval). Reactivating a user whose state has an AML-class reason, and closing
any account, need a second admin: those return **202** with the approval
request. Every route here needs a fresh second factor (step-up) and writes an
audit row in the same transaction as the change.
"""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import (
    get_db,
    get_token_store,
    require_admin,
    require_admin_csrf,
    require_permission,
    require_step_up,
)
from app.core.logger import log
from app.db.models.admin_user import AdminUser
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import User
from app.db.models.user_access_event import UserAccessEvent
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.admin_permissions import has_permission
from app.services.token_store import TokenStore
from app.services.user_access_service import (
    ACCESS_REASON_CODES,
    UserAccessError,
    UserAccessService,
    access_summary,
)
from app.utils.responses import success

router = APIRouter(prefix="/admin", tags=["admin-user-access"])

_WRITE_DEPS = [Depends(require_admin), Depends(require_admin_csrf)]


class AccessChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason_code: str = Field(max_length=32)
    note: str | None = Field(default=None, max_length=1000)
    notify: bool = True
    notify_off_reason: str | None = Field(default=None, max_length=1000)
    case_id: UUID | None = None


class AccessLiftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(min_length=3, max_length=1000)
    notify: bool = True
    notify_off_reason: str | None = Field(default=None, max_length=1000)


class AccessCloseRequest(AccessLiftRequest):
    reason_code: str = Field(max_length=32)


class RevokeSessionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=500)


def _anchor_freeze_dict(db: Session, uid) -> dict | None:
    """Whether WE froze the user's Anchor account (Task 5b), and the last failed
    attempt if any. None when the user has no Anchor deposit account."""
    acct = db.query(AnchorAccount).filter(AnchorAccount.user_id == uid).first()
    if acct is None or not acct.deposit_account_id:
        return None
    return {
        "frozen_by_us_at": (
            acct.compliance_frozen_at.isoformat() if acct.compliance_frozen_at else None
        ),
        "last_error": acct.compliance_freeze_error,
        "closed_by_deletion": acct.status == AnchorAccountStatus.frozen,
    }


def _rid(request: Request):
    return getattr(request.state, "request_id", None)


def _http(exc: UserAccessError | AdminApprovalError) -> HTTPException:
    detail: dict = {"code": exc.code, "message": exc.message}
    if exc.details:
        detail["details"] = exc.details
    return HTTPException(status_code=exc.status, detail=detail)


def _uuid_or_404(user_id: str) -> UUID:
    try:
        return UUID(user_id)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=404, detail={"code": "USER_NOT_FOUND", "message": "User not found"}
        ) from None


def _forbidden(permission: str) -> HTTPException:
    return HTTPException(
        status_code=403,
        detail={"code": "ADMIN_FORBIDDEN", "message": "Your role does not allow this action",
                "details": {"permission": permission}},
    )


def _event_dict(e: UserAccessEvent) -> dict:
    return {
        "id": str(e.id),
        "from_state": e.from_state.value,
        "to_state": e.to_state.value,
        "reason_code": e.reason_code,
        "note": e.note,
        "notify": e.notify,
        "notify_off_reason": e.notify_off_reason,
        "actor_admin_id": str(e.actor_admin_id) if e.actor_admin_id else None,
        "approval_id": str(e.approval_id) if e.approval_id else None,
        "case_id": str(e.case_id) if e.case_id else None,
        "created_at": e.created_at.isoformat() if e.created_at else None,
    }


def _state_body(db: Session, user_id: UUID) -> dict:
    db.expire_all()
    user = db.get(User, user_id)
    return {"user_id": str(user_id), **access_summary(user, with_reason=True)}


async def _revoke_refresh_tokens(token_store: TokenStore, user_id: UUID) -> None:
    # After the commit. If Redis is down the user is still locked out: the
    # state gate refuses every token and every refresh of a suspended user.
    try:
        await token_store.revoke_all(user_id=str(user_id))
    except Exception as exc:  # noqa: BLE001
        log.warning("revoke_all after access change failed err=%s", type(exc).__name__)


@router.get("/users/{user_id}/access", response_model=None)
async def get_user_access(
    user_id: str,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("users.restrict"))],
    db: Annotated[Session, Depends(get_db)],
    limit: int = Query(default=50, ge=1, le=200),
):
    """Current state, internal reason, history. Need to know: ``users.restrict``
    (compliance and super admin), never support or finance."""
    uid = _uuid_or_404(user_id)
    user = db.get(User, uid)
    if user is None:
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND", "message": "User not found"})
    events = (
        db.query(UserAccessEvent)
        .filter(UserAccessEvent.user_id == uid)
        .order_by(UserAccessEvent.created_at.desc(), UserAccessEvent.id)
        .limit(limit)
        .all()
    )
    return success(
        {
            "user_id": str(uid),
            **access_summary(user, with_reason=True),
            "lift_needs_approval": (
                UserAccessService.needs_approval_to_lift(db, user)
                if user.access_state.value in ("restricted", "suspended") else None
            ),
            "reason_codes": list(ACCESS_REASON_CODES),
            "anchor_freeze": _anchor_freeze_dict(db, uid),
            "events": [_event_dict(e) for e in events],
        },
        request_id=_rid(request),
    )


@router.post("/users/{user_id}/restrict", response_model=None, dependencies=_WRITE_DEPS)
async def restrict_user(
    user_id: str,
    body: AccessChangeRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("users.restrict"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
):
    """Block money out; the user still signs in and receives money."""
    uid = _uuid_or_404(user_id)
    try:
        UserAccessService.restrict(
            db, actor=admin, user_id=uid, reason_code=body.reason_code, note=body.note,
            notify=body.notify, notify_off_reason=body.notify_off_reason,
            case_id=body.case_id, request=request,
        )
    except UserAccessError as exc:
        raise _http(exc) from exc
    return success(_state_body(db, uid), request_id=_rid(request))


@router.post("/users/{user_id}/suspend", response_model=None, dependencies=_WRITE_DEPS)
async def suspend_user(
    user_id: str,
    body: AccessChangeRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("users.restrict"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
    token_store: Annotated[TokenStore, Depends(get_token_store)],
):
    """No sign-in, every session revoked now, money out blocked."""
    uid = _uuid_or_404(user_id)
    try:
        UserAccessService.suspend(
            db, actor=admin, user_id=uid, reason_code=body.reason_code, note=body.note,
            notify=body.notify, notify_off_reason=body.notify_off_reason,
            case_id=body.case_id, request=request,
        )
    except UserAccessError as exc:
        raise _http(exc) from exc
    await _revoke_refresh_tokens(token_store, uid)
    return success(_state_body(db, uid), request_id=_rid(request))


@router.post("/users/{user_id}/reactivate", response_model=None, dependencies=_WRITE_DEPS)
async def reactivate_user(
    user_id: str,
    body: AccessLiftRequest,
    request: Request,
    response: Response,
    admin: Annotated[AdminUser, Depends(require_permission("users.restrict"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
):
    """200 when the reason allows a direct lift (``kyc_failure``,
    ``customer_request``); otherwise **202** with a ``user.reactivate``
    approval request that a second admin must approve."""
    uid = _uuid_or_404(user_id)
    user = db.get(User, uid)
    if user is None:
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND", "message": "User not found"})
    if user.access_state.value in ("restricted", "suspended") and (
        UserAccessService.needs_approval_to_lift(db, user)
    ):
        if not has_permission(admin.role, "users.reactivate.request"):
            raise _forbidden("users.reactivate.request")
        try:
            approval = UserAccessService.request_change(
                db, actor=admin, user_id=uid, action="reactivate", note=body.note,
                notify=body.notify, notify_off_reason=body.notify_off_reason,
                reason=body.note, request=request,
            )
        except (UserAccessError, AdminApprovalError) as exc:
            raise _http(exc) from exc
        response.status_code = 202
        return success(
            {"approval_required": True,
             "approval": AdminApprovalService.serialize(db, approval, admin)},
            request_id=_rid(request),
        )
    try:
        UserAccessService.reactivate(
            db, actor=admin, user_id=uid, note=body.note, notify=body.notify,
            notify_off_reason=body.notify_off_reason, request=request,
        )
    except UserAccessError as exc:
        raise _http(exc) from exc
    return success(_state_body(db, uid), request_id=_rid(request))


@router.post("/users/{user_id}/close", response_model=None, dependencies=_WRITE_DEPS)
async def close_user(
    user_id: str,
    body: AccessCloseRequest,
    request: Request,
    response: Response,
    admin: Annotated[AdminUser, Depends(require_permission("users.reactivate.request"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
):
    """Always **202**: closing is permanent, so a second admin approves it."""
    uid = _uuid_or_404(user_id)
    try:
        approval = UserAccessService.request_change(
            db, actor=admin, user_id=uid, action="close", note=body.note, notify=body.notify,
            notify_off_reason=body.notify_off_reason, reason=body.note, request=request,
            close_reason=body.reason_code,
        )
    except (UserAccessError, AdminApprovalError) as exc:
        raise _http(exc) from exc
    response.status_code = 202
    return success(
        {"approval_required": True, "approval": AdminApprovalService.serialize(db, approval, admin)},
        request_id=_rid(request),
    )


@router.post("/users/{user_id}/revoke-sessions", response_model=None, dependencies=_WRITE_DEPS)
async def revoke_user_sessions(
    user_id: str,
    body: RevokeSessionsRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("users.restrict"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
    token_store: Annotated[TokenStore, Depends(get_token_store)],
):
    """Sign the user out on every device (and turn off biometric sign-in)
    without changing their access state."""
    uid = _uuid_or_404(user_id)
    try:
        UserAccessService.revoke_sessions(
            db, actor=admin, user_id=uid, reason=body.reason, request=request
        )
    except UserAccessError as exc:
        raise _http(exc) from exc
    await _revoke_refresh_tokens(token_store, uid)
    return success({"user_id": str(uid), "sessions_revoked": True}, request_id=_rid(request))
