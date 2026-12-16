"""App endpoints for the user's Anchor bank account.

GET  /account/bank               status for the app (never BVN, never the full phone)
POST /account/bank/phone/start   OTP to the phone on the BVN record
POST /account/bank/phone/confirm check the OTP, update the Anchor customer phone
POST /account/bank/activate      tier 2/3 user with no stored BVN retypes it to open an account

The OTP, BVN and full BVN phone never appear in a response body or a log line.
Only `bvn_phone_masked` is returned.
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import (
    get_auth_service,
    get_current_user,
    get_db,
    get_redis,
    require_supported_app,
)
from app.core.config import settings
from app.core.limiter import limiter, per_user_or_ip
from app.core.logger import log
from app.db.models.anchor_account import AnchorAccount
from app.db.models.anchor_account import AnchorAccountStatus as S
from app.db.models.user import KycLevel, User
from app.schemas.anchor_account import (
    BankActivateRequest,
    BankPhoneConfirmRequest,
    BankPhoneStartRequest,
)
from app.services.anchor_account_service import (
    AccountBusy,
    ActivationAlreadyDone,
    ActivationAttemptsExceeded,
    ActivationBvnInUse,
    ActivationBvnMismatch,
    ActivationNeedsSupport,
    ActivationProfileIncomplete,
    ActivationTierTooLow,
    AnchorAccountService,
    AnchorPhoneUpdateUnavailable,
    InvalidPhone,
    NotInPhoneReverify,
    OtpAttemptsExceeded,
    OtpExpired,
    OtpInvalid,
    OtpSendFailed,
    PhoneRequired,
    activation_release_attempt,
    activation_reserve_attempt,
    l5_needs_support,
    passed_bvn_tail,
)
from app.services.anchor_rollout import anchor_enabled_for
from app.services.auth_service import AuthService, OtpCooldownActive, OtpDailyCapExceeded
from app.services.kyc_service import _TIER_REQUIRED_FOR_START
from app.utils.responses import success

router = APIRouter(
    prefix="/account/bank", tags=["account"], dependencies=[Depends(require_supported_app)]
)

_MSG_REJECTED = "We could not confirm your BVN details. Our team will review and contact you."
_MSG_PHONE_REFUSED = (
    "We could not update the phone on your account. Our team will review and contact you."
)
_MSG_ERROR = "Still working on it. We will notify you when your account is ready."

_ERRORS: dict[type[Exception], tuple[int, str, str]] = {
    NotInPhoneReverify: (409, "NOT_IN_PHONE_REVERIFY", "Your account does not need a phone check right now."),
    PhoneRequired: (422, "PHONE_REQUIRED", "Enter the phone number linked to your BVN."),
    InvalidPhone: (422, "INVALID_PHONE_FORMAT", "Enter a valid Nigerian phone number."),
    OtpCooldownActive: (429, "OTP_COOLDOWN_ACTIVE", "Please wait a minute before asking for another code."),
    OtpDailyCapExceeded: (429, "OTP_DAILY_CAP_EXCEEDED", "You have reached the daily limit for codes. Try again tomorrow."),
    OtpSendFailed: (503, "OTP_SEND_FAILED", "We could not send the code. Please try again."),
    OtpInvalid: (400, "INVALID_OTP", "That code is not correct."),
    OtpExpired: (410, "OTP_EXPIRED", "That code has expired. Request a new one."),
    OtpAttemptsExceeded: (429, "OTP_ATTEMPTS_EXCEEDED", "Too many wrong attempts. Request a new code."),
    AccountBusy: (409, "ACCOUNT_BUSY", "Your account is being updated. Please try again shortly."),
    AnchorPhoneUpdateUnavailable: (503, "ANCHOR_UNAVAILABLE", "We could not reach our bank partner. Please try again."),
    ActivationTierTooLow: (409, "BVN_STEP_REQUIRED", "Verify your BVN first to open your account."),
    ActivationAlreadyDone: (409, "ALREADY_ACTIVATED", "Your account is already active."),
    ActivationNeedsSupport: (409, "ACTIVATION_NEEDS_SUPPORT", "We could not open your account. Please contact support."),
    ActivationBvnMismatch: (422, "BVN_MISMATCH", "This BVN does not match the one you verified with."),
    ActivationBvnInUse: (409, "BVN_IN_USE", "This BVN is already linked to another Timpbills account."),
    ActivationAttemptsExceeded: (429, "ACTIVATION_ATTEMPTS_EXCEEDED", "Too many wrong attempts. Try again tomorrow."),
}  # fmt: skip


def get_anchor_client() -> Any:
    from app.integrations.anchor.factory import select_anchor_client  # noqa: PLC0415

    return select_anchor_client()


def _require_enabled(db: Session, user: User) -> None:
    if not anchor_enabled_for(db, user):
        raise HTTPException(
            status_code=409,
            detail={"code": "ANCHOR_DISABLED", "message": "Bank accounts are not available yet."},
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


def _bvn_step_available(db: Session, user: User) -> bool:
    """Same rule as POST /kyc/verify/start for a BVN: the user must be at the
    tier that starts it. Tier 2/3 users cannot, whatever their Anchor row says."""
    return anchor_enabled_for(db, user) and user.kyc_level == _TIER_REQUIRED_FOR_START["bvn"]


def _activation_available(db: Session, user: User, row: AnchorAccount | None = None) -> bool:
    """A verified user (tier 2/3) with no stored BVN: the L5 path. Tier 1 uses
    the normal BVN step (`bvn_step_available`)."""
    return (
        anchor_enabled_for(db, user)
        and user.kyc_level in (KycLevel.tier_2, KycLevel.tier_3)
        and not user.bvn_bidx
        and not l5_needs_support(row)
        and passed_bvn_tail(db, user.id) is not None
    )


def _body(db: Session, row: AnchorAccount | None, user: User) -> dict:
    if not anchor_enabled_for(db, user):
        return {"enabled": False}
    if row is None:
        return {
            "enabled": True,
            "status": S.awaiting_bvn.value,
            "account_number": None,
            "account_name": None,
            "bank_name": settings.ANCHOR_PARTNER_BANK_NAME,
            "bvn_phone_masked": None,
            "needs_phone_input": False,
            "message": None,
            "bvn_step_available": _bvn_step_available(db, user),
            "activation_available": _activation_available(db, user, None),
            "receiving_enabled": False,
        }
    reverify = row.status == S.phone_reverify
    return {
        "enabled": True,
        "status": row.status.value,
        "account_number": row.account_number,
        "account_name": row.account_name,
        "bank_name": row.bank_name or settings.ANCHOR_PARTNER_BANK_NAME,
        "bvn_phone_masked": row.bvn_phone_masked if reverify else None,
        "needs_phone_input": bool(reverify and not row.bvn_phone_ciphertext),
        "message": _message(row),
        "bvn_step_available": _bvn_step_available(db, user),
        "activation_available": _activation_available(db, user, row),
        "receiving_enabled": row.status == S.active,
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
    return success(_body(db, _row(db, user), user), request_id=getattr(request.state, "request_id", None))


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
    _require_enabled(db, user)
    svc = AnchorAccountService(db, anchor)
    try:
        await svc.start_phone_reverify(user.id, phone=body.phone, send_sms=auth._send_otp_sms)
    except tuple(_ERRORS) as exc:
        _raise(exc)
    return success(
        {"sent": True, "resend_available_in": settings.OTP_RESEND_COOLDOWN_SECONDS},
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/phone/confirm", response_model=None)
@limiter.limit("5/minute", key_func=per_user_or_ip)
async def confirm_phone_reverify(
    request: Request,
    body: BankPhoneConfirmRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    anchor: Any = Depends(get_anchor_client),
):
    _require_enabled(db, user)
    svc = AnchorAccountService(db, anchor)
    try:
        row = await svc.confirm_phone_reverify(user.id, body.code)
    except tuple(_ERRORS) as exc:
        _raise(exc)
    if row.status in (S.kyc_pending, S.customer_pending):
        _enqueue_advance(user.id)
    return success(_body(db, row, user), request_id=getattr(request.state, "request_id", None))


@router.post("/activate", response_model=None)
@limiter.limit("5/minute", key_func=per_user_or_ip)
async def activate_existing_user(
    request: Request,
    body: BankActivateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    redis: Any = Depends(get_redis),
):
    """L5. The BVN is read once into the service and never logged or returned."""
    _require_enabled(db, user)
    svc = AnchorAccountService(db, None)
    # One slot is reserved up front (atomic INCR). Only a wrong or already-held
    # BVN keeps it; every other outcome hands it back, so the cap is five failed
    # guesses, not five attempts.
    try:
        await activation_reserve_attempt(redis, user.id)
    except ActivationAttemptsExceeded as exc:
        _raise(exc)
    keep_slot = False
    try:
        row = svc.activate_existing(user, body.bvn, body.gender, body.address)
    except (ActivationBvnMismatch, ActivationBvnInUse, ActivationAlreadyDone) as exc:
        # A different BVN on an activated account is a wrong guess too: without
        # this it would be an unthrottled oracle for the stored BVN.
        keep_slot = True
        _raise(exc)
    except ActivationProfileIncomplete as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "PROFILE_INCOMPLETE",
                "message": "Some details are missing before we can open your account",
                "details": {"fields": exc.fields},
            },
        ) from None
    except tuple(_ERRORS) as exc:
        _raise(exc)
    finally:
        if not keep_slot:
            await activation_release_attempt(redis, user.id)
    _enqueue_advance(user.id)
    return success(_body(db, row, user), request_id=getattr(request.state, "request_id", None))
