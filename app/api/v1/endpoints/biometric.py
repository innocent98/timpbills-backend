import logging
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from loguru import logger
from slowapi.util import get_remote_address

from app.api.deps import (
    get_auth_service,
    get_biometric_service,
    get_current_token_claims,
    get_current_user,
    get_token_store,
)
from app.api.v1.endpoints.auth import _raise
from app.core.config import settings
from app.core.limiter import (
    bio_login_key,
    bio_login_unverified,
    limiter,
    per_user_or_ip,
    pin_login_key,
    set_refresh_sub,
)
from app.core.redis_keys import bsid_from_claims
from app.core.security import create_bio_not_me_token
from app.db.models.biometric_key import BiometricKey
from app.db.models.user import User
from app.schemas.auth import AuthTokens
from app.schemas.biometric import (
    BiometricChallengeRequest,
    BiometricChallengeResponse,
    BiometricEnrollRequest,
    BiometricLoginChallengeRequest,
    BiometricLoginRequest,
    BiometricLoginResponse,
    BiometricNotMeRequest,
    BiometricStatusResponse,
    BiometricUnlockChallengeRequest,
    BiometricUnlockRequest,
    BiometricUnlockResponse,
    BiometricVerifyRequest,
    DeviceId,
)
from app.schemas.pin import VerifyPinResponse
from app.services.auth_service import AuthService
from app.services.biometric_crypto import InvalidBiometricSignature, InvalidPublicKey
from app.services.biometric_service import (
    BiometricLoginDisabled,
    BiometricNotEnrolled,
    BiometricPaused,
    BiometricService,
    ChallengeExpired,
    InvalidBioNotMeToken,
    PinRequired,
)
from app.services.notification_service import (
    NotificationEvent,
    build_biometric_enabled_context,
    build_biometric_sign_in_context,
)
from app.services.pin_service import (
    AccountDisabled,
    InvalidPin,
    InvalidPinLoginToken,
    PinLocked,
    PinNotSet,
    UserNotFound,
)
from app.services.token_store import TokenStore
from app.utils.responses import success
from app.workers.tasks.notification_tasks import dispatch_delay

log = logging.getLogger(__name__)

router = APIRouter(prefix="/auth/biometric", tags=["auth"])


def _rid(request: Request):
    return getattr(request.state, "request_id", None)


def _enabled() -> None:
    if not settings.AUTH_BIOMETRIC_ENABLED:
        _raise("BIOMETRIC_DISABLED")


def _login_enabled() -> None:
    _enabled()
    if not settings.AUTH_BIOMETRIC_LOGIN_ENABLED:
        _raise("BIOMETRIC_LOGIN_DISABLED")


def _raise_for(exc: Exception) -> None:
    """Map a service exception to its envelope code (always raises)."""
    if isinstance(exc, InvalidPinLoginToken):
        _raise("INVALID_TOKEN")
    if isinstance(exc, UserNotFound):
        _raise("USER_NOT_FOUND")
    if isinstance(exc, AccountDisabled):
        _raise("ACCOUNT_DISABLED")
    if isinstance(exc, PinNotSet):
        _raise("PIN_NOT_SET")
    if isinstance(exc, PinLocked):
        _raise("PIN_LOCKED")
    if isinstance(exc, InvalidPin):
        _raise("INVALID_PIN")
    if isinstance(exc, ChallengeExpired):
        _raise("CHALLENGE_EXPIRED")
    if isinstance(exc, BiometricNotEnrolled):
        _raise("BIOMETRIC_NOT_ENROLLED")
    if isinstance(exc, BiometricPaused):
        _raise("BIOMETRIC_PAUSED")
    if isinstance(exc, PinRequired):
        _raise("PIN_REQUIRED")
    if isinstance(exc, InvalidBioNotMeToken):
        _raise("NOT_ME_LINK_INVALID")
    if isinstance(exc, BiometricLoginDisabled):
        _raise("BIOMETRIC_LOGIN_DISABLED")
    if isinstance(exc, InvalidBiometricSignature | InvalidPublicKey):
        _raise("BIOMETRIC_INVALID_SIGNATURE")
    raise exc


async def _unlock_bucket(request: Request, req: BiometricUnlockRequest) -> None:
    set_refresh_sub(request, req.refresh_token)


async def _unlock_challenge_bucket(request: Request, req: BiometricUnlockChallengeRequest) -> None:
    set_refresh_sub(request, req.refresh_token)


async def _bio_login_bucket(
    request: Request,
    svc: BiometricService = Depends(get_biometric_service),
) -> None:
    """Stash the owner of a DB-confirmed key_id + device_id pair for
    ``bio_login_key``, shared by login/challenge and login. Never raises: an
    unknown pair, or a body that does not parse, just leaves the IP bucket in
    effect (the route's own body model then answers 422 or 404 with the normal
    envelope). Reads the raw JSON body instead of declaring a body model, so
    the route's model is the only one that validates (a second declared model
    would repeat every 422 error). Skips the lookup while either kill switch
    is off."""
    if not (settings.AUTH_BIOMETRIC_ENABLED and settings.AUTH_BIOMETRIC_LOGIN_ENABLED):
        return
    try:
        body = await request.json()
        key_id = UUID(str(body["key_id"]))
        device_id = body["device_id"]
    except Exception:  # noqa: BLE001 - a rate-limit key helper must never raise
        # (e.g. RecursionError on a deeply nested text/plain body FastAPI never parsed).
        return
    if not isinstance(device_id, str):
        return
    row = svc.resolve_login_key(key_id=key_id, device_id=device_id)
    if row is not None:
        request.state.bio_login_sub = str(row.user_id)


def _send_sign_in_alert(user: User, row: BiometricKey, biometric_type: str) -> None:
    """Security alert on biometric sign in: push always, email only if the
    address is verified. The email carries the single-use "This was not me"
    link; the token travels in the URL fragment so it never reaches a server
    log or Referer. Raises on enqueue failure (the caller logs, never fails
    the login)."""
    # No verified email means no email is sent: do not mint a token that would
    # only sit in the broker. The push copy never uses the URL.
    not_me_url = ""
    if user.email_verified:
        token = create_bio_not_me_token(user_id=str(user.id))
        not_me_url = f"{settings.MARKETING_BASE_URL}/not-me#t={token}"
    dispatch_delay(
        user_id=str(user.id),
        user_email=user.email if user.email_verified else "",
        event=NotificationEvent.BIOMETRIC_SIGN_IN,
        context=build_biometric_sign_in_context(
            biometric_type=biometric_type,
            platform=row.platform,
            signed_in_at=datetime.now(UTC),
            not_me_url=not_me_url,
        ),
    )


@router.post("/challenge")
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def challenge(
    request: Request,
    req: BiometricChallengeRequest,
    user: User = Depends(get_current_user),
    svc: BiometricService = Depends(get_biometric_service),
):
    _enabled()
    nonce = await svc.create_challenge(
        user_id=user.id, device_id=req.device_id, purpose=req.purpose
    )
    return success(BiometricChallengeResponse(nonce=nonce).model_dump(), request_id=_rid(request))


@router.post("/unlock/challenge")
@limiter.shared_limit("10/minute", scope="pin-login", key_func=pin_login_key)
async def unlock_challenge(
    request: Request,
    req: BiometricUnlockChallengeRequest,
    _bucket: None = Depends(_unlock_challenge_bucket),
    svc: BiometricService = Depends(get_biometric_service),
):
    _enabled()
    try:
        user_id = await svc.user_id_for_unlock_challenge(refresh_token=req.refresh_token)
    except Exception as exc:  # noqa: BLE001 - mapped below
        _raise_for(exc)
    nonce = await svc.create_challenge(user_id=user_id, device_id=req.device_id, purpose="unlock")
    return success(BiometricChallengeResponse(nonce=nonce).model_dump(), request_id=_rid(request))


@router.post("/login/challenge")
@limiter.shared_limit(
    "10/minute",
    scope="bio-login",
    key_func=bio_login_key,
    exempt_when=bio_login_unverified,
)
@limiter.shared_limit("30/minute", scope="bio-login-ip", key_func=get_remote_address)
async def login_challenge(
    request: Request,
    req: BiometricLoginChallengeRequest,
    _bucket: None = Depends(_bio_login_bucket),
    svc: BiometricService = Depends(get_biometric_service),
):
    _login_enabled()
    try:
        nonce = await svc.create_login_challenge(key_id=req.key_id, device_id=req.device_id)
    except Exception as exc:  # noqa: BLE001 - mapped below
        _raise_for(exc)
    return success(BiometricChallengeResponse(nonce=nonce).model_dump(), request_id=_rid(request))


@router.post("/login")
@limiter.shared_limit(
    "10/minute",
    scope="bio-login",
    key_func=bio_login_key,
    exempt_when=bio_login_unverified,
)
@limiter.shared_limit("30/minute", scope="bio-login-ip", key_func=get_remote_address)
async def login(
    request: Request,
    req: BiometricLoginRequest,
    _bucket: None = Depends(_bio_login_bucket),
    svc: BiometricService = Depends(get_biometric_service),
    auth_service: AuthService = Depends(get_auth_service),
    token_store: TokenStore = Depends(get_token_store),
):
    _login_enabled()
    try:
        response, row = await svc.login(
            key_id=req.key_id,
            device_id=req.device_id,
            nonce=req.nonce,
            signature_b64=req.signature,
            auth_service=auth_service,
            token_store=token_store,
        )
    except Exception as exc:  # noqa: BLE001 - mapped below
        _raise_for(exc)
    # Capture everything the response needs before the alert path touches the
    # session, so a concurrent row delete cannot 500 after tokens were saved.
    key_id_str = str(row.key_id) if row is not None else None
    owner_id_str = str(row.user_id) if row is not None else None
    if row is not None:
        # Tokens were issued. A queue failure must never fail the sign in.
        try:
            user = svc.get_login_user(row)
            _send_sign_in_alert(user, row, req.biometric_type)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "biometric sign-in alert enqueue failed",
                user_id=owner_id_str,
                error=str(exc),
                metric="biometric_sign_in_alert_enqueue_failed",
            )
    return success(
        BiometricLoginResponse(**response.model_dump(), key_id=key_id_str).model_dump(),
        request_id=_rid(request),
    )


@router.post("/not-me")
@limiter.limit("5/minute", key_func=get_remote_address)
async def not_me(
    request: Request,
    req: BiometricNotMeRequest,
    svc: BiometricService = Depends(get_biometric_service),
    token_store: TokenStore = Depends(get_token_store),
):
    """Public kill path behind the email "This was not me" link. Deliberately
    not gated by the biometric flags and needs no bearer."""
    try:
        await svc.not_me(token=req.token, token_store=token_store)
    except Exception as exc:  # noqa: BLE001 - mapped below
        _raise_for(exc)
    return success(
        {
            "message": "Done. We signed you out everywhere and turned off biometric "
            "sign in. We recommend resetting your password from the app."
        },
        request_id=_rid(request),
    )


@router.post("/enroll")
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def enroll(
    request: Request,
    req: BiometricEnrollRequest,
    user: User = Depends(get_current_user),
    svc: BiometricService = Depends(get_biometric_service),
    claims: dict = Depends(get_current_token_claims),
):
    _enabled()
    try:
        row = await svc.enroll(
            user=user,
            bsid=bsid_from_claims(claims),
            device_id=req.device_id,
            public_key_b64=req.public_key,
            platform=req.platform,
            pin=req.pin,
            nonce=req.nonce,
            signature_b64=req.signature,
        )
    except Exception as exc:  # noqa: BLE001 - mapped below
        _raise_for(exc)
    # Security alert (push always; email only if verified). Queued after the
    # enroll committed; a queue failure must never fail the enroll.
    try:
        dispatch_delay(
            user_id=str(user.id),
            user_email=user.email if user.email_verified else "",
            event=NotificationEvent.BIOMETRIC_ENABLED,
            context=build_biometric_enabled_context(
                biometric_type=req.biometric_type, platform=req.platform
            ),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("biometric enroll: alert enqueue failed user=%s err=%s", user.id, exc)
    return success(
        BiometricStatusResponse(enabled=True, key_id=str(row.key_id)).model_dump(),
        request_id=_rid(request),
    )


@router.get("")
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def status(
    request: Request,
    device_id: DeviceId,
    user: User = Depends(get_current_user),
    svc: BiometricService = Depends(get_biometric_service),
):
    _enabled()
    has_row = svc.get_key(user_id=user.id) is not None
    key_id = svc.status_for_device(user_id=user.id, device_id=device_id)
    return success(
        BiometricStatusResponse(
            enabled=has_row, key_id=str(key_id) if key_id is not None else None
        ).model_dump(),
        request_id=_rid(request),
    )


@router.post("/unlock")
@limiter.shared_limit("10/minute", scope="pin-login", key_func=pin_login_key)
async def unlock(
    request: Request,
    req: BiometricUnlockRequest,
    _bucket: None = Depends(_unlock_bucket),
    svc: BiometricService = Depends(get_biometric_service),
    token_store: TokenStore = Depends(get_token_store),
):
    _enabled()
    try:
        access, refresh, key_id = await svc.unlock(
            refresh_token=req.refresh_token,
            device_id=req.device_id,
            nonce=req.nonce,
            signature_b64=req.signature,
            token_store=token_store,
        )
    except Exception as exc:  # noqa: BLE001 - mapped below
        _raise_for(exc)
    return success(
        BiometricUnlockResponse(
            key_id=str(key_id),
            tokens=AuthTokens(
                access_token=access,
                refresh_token=refresh,
                expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
            ),
        ).model_dump(),
        request_id=_rid(request),
    )


@router.post("/verify")
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def verify(
    request: Request,
    req: BiometricVerifyRequest,
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_token_claims),
    svc: BiometricService = Depends(get_biometric_service),
):
    _enabled()
    try:
        token = await svc.verify_for_payment(
            bsid=bsid_from_claims(claims),
            user=user,
            device_id=req.device_id,
            nonce=req.nonce,
            signature_b64=req.signature,
        )
    except Exception as exc:  # noqa: BLE001 - mapped below
        _raise_for(exc)
    return success(
        VerifyPinResponse(pin_token=token, expires_in=300).model_dump(),
        request_id=_rid(request),
    )


@router.delete("")
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def revoke(
    request: Request,
    user: User = Depends(get_current_user),
    svc: BiometricService = Depends(get_biometric_service),
):
    _enabled()
    svc.revoke(user_id=user.id)
    return success(BiometricStatusResponse(enabled=False).model_dump(), request_id=_rid(request))
