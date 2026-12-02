"""App endpoints for the user's Anchor bank account.

GET  /account/bank               status for the app (never BVN, never the full phone)
POST /account/bank/phone/start   OTP to the phone on the BVN record
POST /account/bank/phone/confirm check the OTP, update the Anchor customer phone

The OTP, BVN and full BVN phone never appear in a response body or a log line.
Only `bvn_phone_masked` is returned.
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_auth_service, get_current_user, get_db
from app.core.config import settings
from app.core.limiter import limiter, per_user_or_ip
from app.core.logger import log
from app.db.models.anchor_account import AnchorAccount
from app.db.models.anchor_account import AnchorAccountStatus as S
from app.db.models.user import User
from app.schemas.anchor_account import BankPhoneConfirmRequest, BankPhoneStartRequest
from app.services.anchor_account_service import (
    AccountBusy,
    AnchorAccountService,
    AnchorPhoneUpdateUnavailable,
    InvalidPhone,
    NotInPhoneReverify,
    OtpAttemptsExceeded,
    OtpExpired,
    OtpInvalid,
    OtpSendFailed,
    PhoneRequired,
)
from app.services.auth_service import AuthService, OtpCooldownActive, OtpDailyCapExceeded
from app.utils.responses import success

router = APIRouter(prefix="/account/bank", tags=["account"])

_MSG_REJECTED = "We could not confirm your BVN details. Our team will review and contact you."
_MSG_PHONE_REFUSED = (
    "We could not update the phone on your account. Our team will review and contact you."
)
_MSG_ERROR = "Still working on it. We will notify you when your account is ready."

_ERRORS: dict[type[Exception], tuple[int, str, str]] = {
    NotInPhoneReverify: (409, "not_in_phone_reverify", "Your account does not need a phone check right now."),
    PhoneRequired: (422, "phone_required", "Enter the phone number linked to your BVN."),
    InvalidPhone: (422, "invalid_phone", "Enter a valid Nigerian phone number."),
    OtpCooldownActive: (429, "otp_cooldown", "Please wait a minute before asking for another code."),
    OtpDailyCapExceeded: (429, "otp_daily_cap", "You have reached the daily limit for codes. Try again tomorrow."),
    OtpSendFailed: (503, "otp_send_failed", "We could not send the code. Please try again."),
    OtpInvalid: (400, "otp_invalid", "That code is not correct."),
    OtpExpired: (410, "otp_expired", "That code has expired. Request a new one."),
    OtpAttemptsExceeded: (429, "otp_attempts_exceeded", "Too many wrong attempts. Request a new code."),
    AccountBusy: (409, "account_busy", "Your account is being updated. Please try again shortly."),
    AnchorPhoneUpdateUnavailable: (503, "anchor_unavailable", "We could not reach our bank partner. Please try again."),
}  # fmt: skip


def get_anchor_client() -> Any:
    from app.integrations.anchor.factory import select_anchor_client  # noqa: PLC0415

    return select_anchor_client()


def _require_enabled() -> None:
    if not settings.ANCHOR_ENABLED:
        raise HTTPException(
            status_code=409,
            detail={"code": "anchor_disabled", "message": "Bank accounts are not available yet."},
        )


def _raise(exc: Exception) -> None:
    mapped = _ERRORS.get(type(exc))
    if mapped is None:
        raise exc
    status, code, message = mapped
    raise HTTPException(status_code=status, detail={"code": code, "message": message})


def _message(row: AnchorAccount) -> str | None:
    if row.status == S.kyc_rejected:
        return (
            _MSG_PHONE_REFUSED if row.rejection_reason == "phone_update_refused" else _MSG_REJECTED
        )
    if row.status == S.kyc_error:
        return _MSG_ERROR
    return None


def _body(row: AnchorAccount | None) -> dict:
    if not settings.ANCHOR_ENABLED:
        return {"enabled": False}
    if row is None:
        return {
            "enabled": True,
            "status": S.awaiting_bvn.value,
            "account_number": None,
            "account_name": None,
            "bank_name": None,
            "bvn_phone_masked": None,
            "needs_phone_input": False,
            "message": None,
        }
    reverify = row.status == S.phone_reverify
    return {
        "enabled": True,
        "status": row.status.value,
        "account_number": row.account_number,
        "account_name": row.account_name,
        "bank_name": row.bank_name,
        "bvn_phone_masked": row.bvn_phone_masked if reverify else None,
        "needs_phone_input": bool(reverify and not row.bvn_phone_ciphertext),
        "message": _message(row),
    }


def _row(db: Session, user: User) -> AnchorAccount | None:
    return db.execute(
        select(AnchorAccount).where(AnchorAccount.user_id == user.id)
    ).scalar_one_or_none()


def _enqueue_advance(user_id: Any) -> None:
    """Best effort: the committed state is already correct; the sweep retries."""
    from app.workers.tasks.anchor_tasks import open_anchor_account  # noqa: PLC0415

    try:
        open_anchor_account.delay(str(user_id))
    except Exception as exc:  # noqa: BLE001
        log.error(
            "account/bank: could not enqueue open_anchor_account user_id=%s err=%s",
            user_id,
            type(exc).__name__,
        )


@router.get("", response_model=None)
def get_bank_account(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return success(_body(_row(db, user)), request_id=getattr(request.state, "request_id", None))


@router.post("/phone/start", response_model=None)
@limiter.limit("5/minute", key_func=per_user_or_ip)
async def start_phone_reverify(
    request: Request,
    body: BankPhoneStartRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    auth: AuthService = Depends(get_auth_service),
    anchor: Any = Depends(get_anchor_client),
):
    _require_enabled()
    svc = AnchorAccountService(db, anchor)
    try:
        await svc.start_phone_reverify(user.id, phone=body.phone, send_sms=auth._send_otp_sms)
    except tuple(_ERRORS) as exc:
        _raise(exc)
    return success({"sent": True}, request_id=getattr(request.state, "request_id", None))


@router.post("/phone/confirm", response_model=None)
@limiter.limit("5/minute", key_func=per_user_or_ip)
async def confirm_phone_reverify(
    request: Request,
    body: BankPhoneConfirmRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    anchor: Any = Depends(get_anchor_client),
):
    _require_enabled()
    svc = AnchorAccountService(db, anchor)
    try:
        row = await svc.confirm_phone_reverify(user.id, body.code)
    except tuple(_ERRORS) as exc:
        _raise(exc)
    if row.status in (S.kyc_pending, S.customer_pending):
        _enqueue_advance(user.id)
    return success(_body(row), request_id=getattr(request.state, "request_id", None))
