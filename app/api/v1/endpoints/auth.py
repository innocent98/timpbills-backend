from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Header, HTTPException, Request
from fastapi import status as http_status
from loguru import logger
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.deps import (
    get_auth_service,
    get_current_token_claims,
    get_current_user,
    get_db,
    get_pin_service,
    get_token_revocation_service,
    get_token_store,
)
from app.core.config import settings
from app.core.limiter import limiter, per_user_or_ip, pin_login_bucket, pin_login_key
from app.core.redis_keys import bsid_from_claims
from app.core.security import decode_token, hash_password_async, verify_password_async
from app.db.models.biometric_key import BiometricKey
from app.db.models.user import User
from app.schemas.auth import (
    AuthTokens,
    ForgotPasswordRequest,
    LoginRequest,
    LogoutRequest,
    PhoneResendRequest,
    PhoneVerifyRequest,
    PinLoginRequest,
    PinLoginResponse,
    RefreshRequest,
    RegisterRequest,
    ResetPasswordRequest,
    SendEmailOtpRequest,
    SetPinFirstTimeRequest,
    VerifyEmailOtpRequest,
    VerifyPhoneOtpRequest,
)
from app.schemas.password_change import PasswordChangeRequest
from app.schemas.phone_change import PhoneChangeConfirm, PhoneChangeRequest
from app.schemas.pin import VerifyPinRequest, VerifyPinResponse
from app.schemas.pin_change import PinChangeRequest
from app.schemas.user_update import GenderEnum, IdentityOut, UserResponse, UserUpdateRequest
from app.services.auth_service import AuthService
from app.services.biometric_revocation import delete_biometric_key
from app.services.identity_lock import FieldLocked, check_update, identity
from app.services.pin_service import (
    AccountDisabled,
    InvalidPin,
    InvalidPinLoginToken,
    PinLocked,
    PinNotSet,
    PinService,
    UserNotFound,
)
from app.services.token_revocation_service import TokenRevocationService
from app.services.token_store import TokenStore
from app.utils.responses import success

router = APIRouter(prefix="/auth", tags=["auth"])


def _build_me_response(user: User, db: Session) -> UserResponse:
    """Project a User row to the public /me shape.

    Centralised so GET and PATCH /me cannot drift — both must surface
    the same view of identity + verification + profile-extension fields.

    NOTE on the field rename: the ORM column is ``is_phone_verified`` but
    the response field is ``phone_verified`` (matches mobile's existing
    contract). We keep the rename in this single place.
    """
    from app.core.config import settings

    bio_row = db.query(BiometricKey).filter(BiometricKey.user_id == user.id).first()
    return UserResponse(
        user_id=str(user.id),
        email=user.email,
        phone=user.phone,
        full_name=user.full_name,
        email_verified=user.email_verified,
        phone_verified=user.is_phone_verified,
        pin_set=user.pin_hash is not None,
        kyc_level=user.kyc_level.numeric,
        date_of_birth=user.date_of_birth,
        gender=user.gender,
        address=user.address,
        avatar_url=user.avatar_url,
        biometric_available=settings.AUTH_BIOMETRIC_ENABLED,
        biometric_enabled=bio_row is not None,
        biometric_device_id=bio_row.device_id if bio_row is not None else None,
        biometric_login_available=(
            settings.AUTH_BIOMETRIC_ENABLED and settings.AUTH_BIOMETRIC_LOGIN_ENABLED
        ),
        access_state=user.access_state.value if user.access_state else "active",
        identity=IdentityOut(**identity(user)),
    )

_ERROR_MAP: dict[str, tuple[int, str]] = {
    "USER_ALREADY_EXISTS": (409, "User already exists"),
    # Register / email resend: the provider refused or failed the OTP send.
    # Retryable: a register retry with the same details resumes the signup.
    "OTP_SEND_FAILED": (
        503,
        "We could not send your verification code. Please try again.",
    ),
    "USER_NOT_FOUND": (404, "User not found"),
    "INVALID_PHONE_FORMAT": (400, "Invalid phone number format"),
    "NO_ACTIVE_OTP": (400, "No active OTP"),
    "OTP_EXPIRED": (410, "OTP expired"),
    "OTP_ATTEMPTS_EXCEEDED": (429, "Too many attempts"),
    "INVALID_OTP": (400, "Invalid OTP"),
    "INVALID_CREDENTIALS": (401, "Invalid credentials"),
    "INVALID_TOKEN": (401, "Invalid or expired token"),
    "EMAIL_ALREADY_VERIFIED": (409, "Email already verified"),
    "PHONE_ALREADY_VERIFIED": (409, "Phone already verified"),
    "EMAIL_NOT_VERIFIED": (403, "Email not verified"),
    "ACCOUNT_DISABLED": (403, "Account is disabled"),
    "IDEMPOTENCY_KEY_REQUIRED": (400, "Idempotency-Key header required"),
    "IDEMPOTENCY_CONFLICT":     (409, "Idempotency key reused with different request"),
    "PIN_NOT_SET":        (400, "PIN has not been set"),
    "PIN_LOCKED":         (423, "PIN is locked due to too many attempts"),
    "INVALID_PIN":        (401, "Invalid PIN"),
    "PIN_TOKEN_REQUIRED": (401, "X-Pin-Token header required"),
    "INVALID_PIN_TOKEN":  (401, "Invalid or expired PIN token"),
    # B13: /auth/pin-login kill switch.
    "PIN_LOGIN_DISABLED": (503, "PIN-based login is temporarily disabled"),
    # Biometric unlock + payments.
    "BIOMETRIC_DISABLED": (503, "Biometric authentication is temporarily disabled"),
    "BIOMETRIC_NOT_ENROLLED": (404, "Biometrics are not enrolled for this account"),
    "BIOMETRIC_INVALID_SIGNATURE": (401, "Biometric verification failed"),
    "CHALLENGE_EXPIRED": (410, "Biometric challenge expired or already used"),
    # Passwordless biometric login.
    "BIOMETRIC_LOGIN_DISABLED": (503, "Biometric sign in is temporarily disabled"),
    "BIOMETRIC_PAUSED": (423, "Biometric sign in is paused for a short while"),
    "NOT_ME_LINK_INVALID": (410, "This link has expired or was already used"),
    "PIN_REQUIRED": (403, "Enter your PIN to approve your first payment after signing in"),
    # B11: /auth/pin/set scoped-token contract.
    "INVALID_PIN_SETUP_TOKEN": (401, "Invalid or expired pin_setup token"),
    "GATES_NOT_MET":           (400, "Email or phone verification not complete"),
    "PIN_ALREADY_SET":         (409, "PIN already set; use /pin/change instead"),
    # Sprint 5c · Task 5.1 — phone change flow.
    "PHONE_ALREADY_IN_USE": (409, "Phone already in use by another account"),
    "INVALID_REQUEST":      (400, "Invalid or expired phone change request"),
    "USER_MISMATCH":        (403, "Phone change request belongs to a different user"),
    # Sprint 5c · Task 6.1 — soft-delete re-register block.
    "PHONE_RECENTLY_DELETED": (
        409,
        "This phone number was recently used by a deleted account. Try again after 30 days.",
    ),
    "EMAIL_RECENTLY_DELETED": (
        409,
        "This email was recently used by a deleted account. Try again after 30 days.",
    ),
}


def _raise(code: str) -> None:
    http_code, msg = _ERROR_MAP.get(code, (500, code))
    raise HTTPException(status_code=http_code, detail={"code": code, "message": msg})


@router.post("/register", status_code=201)
@limiter.limit("3/minute")
async def register(
    request: Request,
    req: RegisterRequest,
    svc: AuthService = Depends(get_auth_service),
):
    try:
        res = await svc.register(req)
    except ValueError as e:
        _raise(str(e))
    return success(res.model_dump(), request_id=getattr(request.state, "request_id", None))


# ---------------------------------------------------------------------------
# Email verification
# ---------------------------------------------------------------------------

@router.post("/email/verify")
@limiter.limit("5/minute")
async def verify_email_otp(
    request: Request,
    req: VerifyEmailOtpRequest,
    svc: AuthService = Depends(get_auth_service),
):
    try:
        res = await svc.verify_email_otp(req)
    except ValueError as e:
        _raise(str(e))
    return success(res.model_dump(), request_id=getattr(request.state, "request_id", None))


@router.post("/email/resend")
@limiter.limit("3/minute")
async def resend_email_otp(
    request: Request,
    req: SendEmailOtpRequest,
    svc: AuthService = Depends(get_auth_service),
):
    try:
        await svc.send_email_otp(req.email)
    except ValueError as e:
        _raise(str(e))
    return success({"ok": True}, request_id=getattr(request.state, "request_id", None))


# ---------------------------------------------------------------------------
# Phone verification — signup + existing-user migration (UNAUTHENTICATED)
#
# B10: distinct from /phone/verify-otp below, which is the authenticated
# in-session Tier 1 upgrade flow for an already-logged-in user. This route
# mirrors /auth/email/verify: it's how a freshly-registered (or migrating)
# user finishes the phone gate before any tokens exist, and it returns the
# same next_action / pin_setup_token shape as /email/verify.
# ---------------------------------------------------------------------------

@router.post("/phone/verify")
@limiter.limit("5/minute")
async def verify_phone_otp_signup(
    request: Request,
    req: PhoneVerifyRequest,
    svc: AuthService = Depends(get_auth_service),
):
    """Signup + migration phone verification (no auth required).

    Distinct from /phone/verify-otp which is authenticated and is part
    of the in-session tier_1 upgrade flow for an already-logged-in user.
    """
    try:
        res = await svc.verify_phone_otp_unauthed(phone=req.phone, code=req.code)
    except ValueError as e:
        _raise(str(e))
    return success(
        res.model_dump(),
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/phone/resend")
@limiter.limit("3/minute")
async def resend_phone_otp_signup(
    request: Request,
    req: PhoneResendRequest,
    svc: AuthService = Depends(get_auth_service),
):
    """Signup phone-OTP resend (no auth required).

    Distinct from the authenticated /phone/send-otp below (in-session Tier 1
    upgrade for an already-logged-in user). Mobile calls this before any
    tokens exist, so there is no bearer requirement. Returns
    ``{"phone_otp_sent": bool}`` — False when the cooldown / daily-cap helper
    blocked the send.
    """
    try:
        res = await svc.resend_phone_otp_unauthed(phone=req.phone)
    except ValueError as e:
        _raise(str(e))
    return success(res, request_id=getattr(request.state, "request_id", None))


# ---------------------------------------------------------------------------
# Phone verification (authenticated, on-demand Tier 1 upgrade)
# ---------------------------------------------------------------------------

@router.post("/phone/send-otp")
@limiter.limit("3/minute")
async def send_phone_otp(
    request: Request,
    svc: AuthService = Depends(get_auth_service),
    user: User = Depends(get_current_user),
):
    try:
        await svc.send_phone_otp(user_id=user.id)
    except ValueError as e:
        _raise(str(e))
    return success({"ok": True}, request_id=getattr(request.state, "request_id", None))


@router.post("/phone/verify-otp")
@limiter.limit("5/minute")
async def verify_phone_otp(
    request: Request,
    req: VerifyPhoneOtpRequest,
    svc: AuthService = Depends(get_auth_service),
    user: User = Depends(get_current_user),
):
    try:
        res = await svc.verify_phone_otp(user_id=user.id, code=req.code)
    except ValueError as e:
        _raise(str(e))
    return success(res.model_dump(), request_id=getattr(request.state, "request_id", None))


# ---------------------------------------------------------------------------
# Phone change (Sprint 5c · Task 5.1)
#
# Distinct from /phone/send-otp + /phone/verify-otp above (which upgrade a
# Tier 0 → Tier 1 by verifying the phone on file). This pair lets an
# already-verified user rotate to a *different* phone number — OTP is
# delivered to the NEW phone to prove control, and confirm revokes every
# outstanding session.
# ---------------------------------------------------------------------------

@router.post("/phone/change-request")
@limiter.limit("3/minute")
async def request_phone_change_endpoint(
    request: Request,
    req: PhoneChangeRequest,
    svc: AuthService = Depends(get_auth_service),
    user: User = Depends(get_current_user),
):
    try:
        request_id = await svc.request_phone_change(
            user_id=user.id, new_phone=req.new_phone,
        )
    except ValueError as e:
        _raise(str(e))
    return success(
        {"request_id": request_id},
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/phone/change-confirm")
@limiter.limit("5/minute")
async def confirm_phone_change_endpoint(
    request: Request,
    req: PhoneChangeConfirm,
    svc: AuthService = Depends(get_auth_service),
    user: User = Depends(get_current_user),
):
    try:
        await svc.confirm_phone_change(
            user_id=user.id, request_id=req.request_id, otp=req.otp,
        )
    except ValueError as e:
        _raise(str(e))
    return success(
        {"ok": True},
        request_id=getattr(request.state, "request_id", None),
    )


# ---------------------------------------------------------------------------
# Standard auth endpoints
# ---------------------------------------------------------------------------

@router.post("/login")
@limiter.limit("5/minute")
async def login(
    request: Request,
    req: LoginRequest,
    svc: AuthService = Depends(get_auth_service),
):
    try:
        res = await svc.login(req)
    except ValueError as e:
        _raise(str(e))
    return success(res.model_dump(), request_id=getattr(request.state, "request_id", None))


@router.post("/refresh")
async def refresh(
    request: Request,
    req: RefreshRequest,
    svc: AuthService = Depends(get_auth_service),
):
    try:
        res = await svc.refresh(req.refresh_token)
    except ValueError as e:
        _raise(str(e))
    return success(res.model_dump(), request_id=getattr(request.state, "request_id", None))


# ---------------------------------------------------------------------------
# B13: cold-start PIN login.
#
# Mobile boots without a fresh access token but still holds the persisted
# refresh. It asks the user for their PIN and trades {refresh_token, pin}
# for a brand-new access+refresh pair.  Replay defence is identical to
# /auth/refresh (an already-rotated jti nukes every session).
# ---------------------------------------------------------------------------

@router.post("/pin-login")
@limiter.shared_limit("10/minute", scope="pin-login", key_func=pin_login_key)
async def pin_login(
    request: Request,
    req: PinLoginRequest,
    _bucket: None = Depends(pin_login_bucket),
    svc: PinService = Depends(get_pin_service),
    token_store: TokenStore = Depends(get_token_store),
):
    """Cold-start PIN login. Takes {refresh_token, pin} → fresh access+refresh.

    Reuses PinService lockout (5 wrong attempts → 30-minute freeze), and the
    refresh-rotation / replay-detection contract from /auth/refresh.
    """
    from app.core.config import settings
    if not settings.AUTH_PIN_LOGIN_ENABLED:
        _raise("PIN_LOGIN_DISABLED")

    try:
        access, refresh_tok = await svc.pin_login(
            refresh_token=req.refresh_token,
            pin=req.pin,
            token_store=token_store,
        )
    except InvalidPinLoginToken:
        _raise("INVALID_TOKEN")
    except UserNotFound:
        _raise("USER_NOT_FOUND")
    except AccountDisabled:
        _raise("ACCOUNT_DISABLED")
    except PinNotSet:
        _raise("PIN_NOT_SET")
    except PinLocked:
        _raise("PIN_LOCKED")
    except InvalidPin:
        _raise("INVALID_PIN")

    expires_in = settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    return success(
        PinLoginResponse(
            tokens=AuthTokens(
                access_token=access,
                refresh_token=refresh_tok,
                expires_in=expires_in,
            ),
        ).model_dump(),
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/logout", status_code=http_status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    body: LogoutRequest | None = Body(default=None),
    claims: dict = Depends(get_current_token_claims),
    revocation_svc: TokenRevocationService = Depends(get_token_revocation_service),
    token_store: TokenStore = Depends(get_token_store),
    db: Session = Depends(get_db),
):
    """Revoke the current access token (and optionally the refresh token).

    Idempotent: calling logout twice with the same bearer succeeds —
    the second call writes the same blocklist entry with the same TTL
    floor. The route returns 204 either way.

    The access token's jti is added to the JWT blocklist
    (``revoked:jwt:{jti}``) for the remainder of its lifetime. If the
    body carries a refresh token, its rotation entry is also dropped
    from ``RedisTokenStore`` — the next /refresh attempt with that
    token surfaces as the existing replay-detection branch and nukes
    every session for the user.
    """
    jti = claims.get("jti")
    exp = int(claims.get("exp", 0))
    if jti and exp:
        await revocation_svc.revoke(jti=jti, exp_unix_seconds=exp)

    if body and body.refresh_token:
        try:
            refresh_payload = decode_token(body.refresh_token)
        except Exception:  # noqa: BLE001 — silently ignore bad refresh tokens
            refresh_payload = None
        if (
            refresh_payload
            and refresh_payload.get("typ") == "refresh"
            and refresh_payload.get("jti")
            and refresh_payload.get("sub") == claims.get("sub")
        ):
            await token_store.revoke(
                user_id=refresh_payload["sub"],
                jti=refresh_payload["jti"],
            )

    # Logout is a session reset: the device key must not outlive it, unless
    # passwordless biometric sign in is on (the key then survives sign out so
    # the user can come back with a fingerprint). Runs after both token
    # revocations and never changes logout's outcome.
    keep_key = bool(
        settings.AUTH_BIOMETRIC_ENABLED and settings.AUTH_BIOMETRIC_LOGIN_ENABLED
    )
    try:
        biometric_user_id = UUID(str(claims.get("sub")))
    except (TypeError, ValueError):
        biometric_user_id = None  # no parseable sub: nothing to clear
    if biometric_user_id is not None and not keep_key:
        try:
            delete_biometric_key(db, biometric_user_id)
            db.commit()
        except SQLAlchemyError as exc:
            db.rollback()
            logger.warning(
                "logout: biometric key delete failed",
                user_id=str(biometric_user_id),
                error_type=type(exc).__name__,
            )
    return None


@router.post("/pin/set")
@limiter.limit("3/minute")
async def set_pin(
    request: Request,
    req: SetPinFirstTimeRequest,
    x_pin_setup_token: str = Header(..., alias="X-Pin-Setup-Token"),
    svc: AuthService = Depends(get_auth_service),
    revocation_svc: TokenRevocationService = Depends(get_token_revocation_service),
):
    """First-time PIN setup. Requires a scoped pin_setup token issued by
    /auth/email/verify, /auth/phone/verify, or /auth/login. One-time use:
    the scoped token's jti is blocklisted on success.

    Distinct from /pin/change (which requires bearer auth + the current
    PIN). This endpoint is the only path that turns a freshly-verified
    account into a logged-in session: success mints a full access+refresh
    pair under the same shape as /auth/login.
    """
    try:
        res = await svc.set_pin_first_time(
            scoped_token=x_pin_setup_token,
            pin=req.pin,
            revocation_svc=revocation_svc,
        )
    except ValueError as e:
        _raise(str(e))
    return success(
        res.model_dump(),
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/pin/change")
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def change_pin(
    request: Request,
    req: PinChangeRequest,
    svc: PinService = Depends(get_pin_service),
    token_store: TokenStore = Depends(get_token_store),
    user: User = Depends(get_current_user),
):
    """Rotate an existing PIN. Requires the current PIN AND this device's
    live refresh token (a bearer access token alone is not enough).

    The refresh token is verified first (401 INVALID_TOKEN, nothing
    revoked); the old PIN then goes through the shared PIN lockout
    (INVALID_PIN / PIN_LOCKED). On success every session is revoked and
    ``tokens`` is a fresh pair for this device - the app MUST replace its
    stored tokens. Transition fallback: an ABSENT ``refresh_token`` still
    changes the PIN (lockout applies) but revokes nothing and returns
    ``{ok: true}``; a present-but-bad one is always 401. Distinct from
    /pin/set (first PIN).
    """
    try:
        result = await svc.change_pin(
            user=user,
            refresh_token=req.refresh_token,
            old_pin=req.old_pin,
            new_pin=req.new_pin,
            token_store=token_store,
        )
    except InvalidPinLoginToken:
        _raise("INVALID_TOKEN")
    except PinNotSet:
        _raise("PIN_NOT_SET")
    except PinLocked:
        _raise("PIN_LOCKED")
    except InvalidPin:
        _raise("INVALID_PIN")
    if result is None:
        # TODO(remove once app >= 1.2.5+8 is the minimum supported version):
        # legacy request without refresh_token; nothing was revoked.
        return success(
            {"ok": True}, request_id=getattr(request.state, "request_id", None)
        )
    access, refresh_tok = result
    return success(
        {
            "ok": True,
            "tokens": AuthTokens(
                access_token=access,
                refresh_token=refresh_tok,
                expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
            ).model_dump(),
        },
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/password/forgot")
@limiter.limit("3/minute")
async def forgot_password(
    request: Request,
    req: ForgotPasswordRequest,
    background_tasks: BackgroundTasks,
    svc: AuthService = Depends(get_auth_service),
):
    # Everything (lookup, code hash, SMS/email send) runs after the response, so
    # response time is the same for a registered and an unknown identifier. The
    # request-scoped session and clients stay open until the task finishes.
    background_tasks.add_task(_send_password_reset, svc, req.identifier)
    return success({"ok": True}, request_id=getattr(request.state, "request_id", None))


async def _send_password_reset(svc: AuthService, identifier: str) -> None:
    try:
        await svc.forgot_password(identifier)
    except Exception as exc:  # noqa: BLE001 - nobody is left to tell; never raise
        # The identifier (phone or email) is deliberately not logged.
        # error, not warning: with the 500 gone this line is the only signal
        # of a total delivery failure.
        logger.error("auth: password reset send failed err={}", exc)


@router.post("/password/reset")
async def reset_password(
    request: Request,
    req: ResetPasswordRequest,
    svc: AuthService = Depends(get_auth_service),
):
    try:
        await svc.reset_password(
            identifier=req.identifier, code=req.code, new_password=req.new_password
        )
    except ValueError as e:
        _raise(str(e))
    return success({"ok": True}, request_id=getattr(request.state, "request_id", None))


@router.post("/password/change", status_code=http_status.HTTP_204_NO_CONTENT)
@limiter.limit("5/minute")
async def change_password(
    request: Request,
    payload: PasswordChangeRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    token_store: TokenStore = Depends(get_token_store),
):
    """Change the authenticated user's password and revoke ALL sessions.

    Flow:
      1. Verify the supplied ``old_password`` matches the stored hash.
         400 with INVALID_CREDENTIALS on mismatch — same code shape as
         /auth/login uses, so mobile can reuse the same handler.
      2. Re-hash ``new_password`` and write it back.
      3. Stamp ``users.tokens_revoked_at = now()`` — every access token
         issued before this instant is now rejected at the gate via
         ``get_current_user``.
      4. Revoke every refresh token in the rotation keyspace
         (``RedisTokenStore.revoke_all``) so the user's existing devices
         can't refresh themselves back to life.

    Returns 204 — the caller's own current token is now revoked too, so
    we deliberately don't echo any state back. The mobile flow is:
    receive 204 → discard local tokens → re-login.

    Rate-limited 5/min to avoid letting a stolen access token brute-force
    the old password by repeatedly trying values.
    """
    if not await verify_password_async(payload.old_password, user.password_hash):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_CREDENTIALS",
                "message": "Current password is incorrect",
            },
        )

    user.password_hash = await hash_password_async(payload.new_password)
    user.tokens_revoked_at = datetime.now(UTC)
    db.add(user)
    delete_biometric_key(db, user.id)
    db.commit()

    # Revoke every outstanding refresh token. The access-token side is
    # covered by ``tokens_revoked_at`` — no per-jti scan needed because
    # the gate consults ``user.tokens_revoked_at`` on every protected
    # call.
    await token_store.revoke_all(user_id=str(user.id))
    return None


# ---------------------------------------------------------------------------
# Session validation — used by Flutter splash to trust a stale access token
# ---------------------------------------------------------------------------

@router.get("/me")
async def me(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return success(
        _build_me_response(user, db).model_dump(mode="json"),
        request_id=getattr(request.state, "request_id", None),
    )


@router.patch("/me")
async def patch_me(
    request: Request,
    payload: UserUpdateRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Partially update the authenticated user's profile.

    Only ``full_name`` / ``date_of_birth`` / ``gender`` / ``address`` are
    editable here. Pydantic's ``extra="forbid"`` rejects ``email`` and
    ``phone`` (which have dedicated verification flows) with 422 before
    we reach this body. ``model_dump(exclude_unset=True)`` makes this a
    true PATCH — keys the client did not send are left untouched.
    """
    update_dict = payload.model_dump(exclude_unset=True)

    # GenderEnum serialises to the enum member by default; the DB column
    # holds the raw string ("male"/"female"/...), so unwrap before assign.
    if "gender" in update_dict and isinstance(update_dict["gender"], GenderEnum):
        update_dict["gender"] = update_dict["gender"].value

    # Identity-verified fields are fixed (gap 19; rule in identity_lock): the
    # BVN name and gender, and the date of birth (betting's 18+ rule reads it).
    # The whole request is refused, nothing is applied.
    try:
        check_update(user, update_dict)
    except FieldLocked as locked:
        raise HTTPException(
            status_code=409,
            detail={"code": locked.code, "message": locked.message},
        ) from None

    for key, value in update_dict.items():
        setattr(user, key, value)

    db.add(user)
    db.commit()
    db.refresh(user)

    return success(
        _build_me_response(user, db).model_dump(mode="json"),
        request_id=getattr(request.state, "request_id", None),
    )


# ---------------------------------------------------------------------------
# PIN verification — issues a short-lived money-ops JWT
# ---------------------------------------------------------------------------

@router.post("/pin/verify", response_model=None)
@limiter.limit("5/minute")
async def verify_pin_endpoint(
    request: Request,
    body: VerifyPinRequest,
    svc: PinService = Depends(get_pin_service),
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_token_claims),
):
    try:
        token = await svc.verify_async(
            user_id=user.id, pin=body.pin, bsid=bsid_from_claims(claims)
        )
    except PinNotSet:
        _raise("PIN_NOT_SET")
    except PinLocked:
        _raise("PIN_LOCKED")
    except InvalidPin:
        _raise("INVALID_PIN")

    return success(
        VerifyPinResponse(pin_token=token, expires_in=300).model_dump(),
        request_id=getattr(request.state, "request_id", None),
    )
