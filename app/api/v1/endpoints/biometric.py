import logging

from fastapi import APIRouter, Depends, Request

from app.api.deps import get_biometric_service, get_current_user, get_token_store
from app.api.v1.endpoints.auth import _raise
from app.core.config import settings
from app.core.limiter import limiter, per_user_or_ip, pin_login_key, set_refresh_sub
from app.db.models.user import User
from app.schemas.auth import AuthTokens
from app.schemas.biometric import (
    BiometricChallengeRequest,
    BiometricChallengeResponse,
    BiometricEnrollRequest,
    BiometricStatusResponse,
    BiometricUnlockChallengeRequest,
    BiometricUnlockRequest,
    BiometricUnlockResponse,
    BiometricVerifyRequest,
    DeviceId,
)
from app.schemas.pin import VerifyPinResponse
from app.services.biometric_crypto import InvalidBiometricSignature, InvalidPublicKey
from app.services.biometric_service import (
    BiometricNotEnrolled,
    BiometricService,
    ChallengeExpired,
)
from app.services.notification_service import (
    NotificationEvent,
    build_biometric_enabled_context,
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
    if isinstance(exc, InvalidBiometricSignature | InvalidPublicKey):
        _raise("BIOMETRIC_INVALID_SIGNATURE")
    raise exc


async def _unlock_bucket(request: Request, req: BiometricUnlockRequest) -> None:
    set_refresh_sub(request, req.refresh_token)


async def _unlock_challenge_bucket(
    request: Request, req: BiometricUnlockChallengeRequest
) -> None:
    set_refresh_sub(request, req.refresh_token)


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
    return success(
        BiometricChallengeResponse(nonce=nonce).model_dump(), request_id=_rid(request)
    )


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
    nonce = await svc.create_challenge(
        user_id=user_id, device_id=req.device_id, purpose="unlock"
    )
    return success(
        BiometricChallengeResponse(nonce=nonce).model_dump(), request_id=_rid(request)
    )


@router.post("/enroll")
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def enroll(
    request: Request,
    req: BiometricEnrollRequest,
    user: User = Depends(get_current_user),
    svc: BiometricService = Depends(get_biometric_service),
):
    _enabled()
    try:
        row = await svc.enroll(
            user=user,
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
    svc: BiometricService = Depends(get_biometric_service),
):
    _enabled()
    try:
        token = await svc.verify_for_payment(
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
    return success(
        BiometricStatusResponse(enabled=False).model_dump(), request_id=_rid(request)
    )
