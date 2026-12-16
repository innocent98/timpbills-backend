import hmac
import math
import time
from uuid import UUID

from fastapi import Cookie, Depends, Header, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from jwt import PyJWTError
from redis.asyncio import Redis
from sqlalchemy.orm import Session

from app.core import request_context
from app.core.config import settings
from app.core.logger import log
from app.core.redis_keys import (
    bio_pay_block_unbound_key,
    bio_pay_ok_key,
    bsid_from_claims,
)
from app.core.security import decode_token, token_issued_at_or_before
from app.db.models.admin_user import AdminUser
from app.db.models.user import User
from app.db.session import SessionLocal
from app.integrations.base import SmsProvider
from app.integrations.email import factory as _email_factory
from app.integrations.email.base import EmailProvider
from app.integrations.termii import factory as _termii_factory
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_permissions import ALL_PERMISSIONS, has_permission
from app.services.admin_session_store import AdminSessionStore
from app.services.app_build_tracker import record_last_seen
from app.services.auth_service import AuthService
from app.services.bank_suggest_service import BankSuggestService
from app.services.bank_transfer_lookup_service import BankTransferLookupService
from app.services.betting_service import BettingService
from app.services.epin_service import EpinService
from app.services.gift_card_service import GiftCardService
from app.services.money_request_service import MoneyRequestService
from app.services.p2p_recipient_service import P2PRecipientService
from app.services.token_store import RedisTokenStore, TokenStore
from app.services.user_access_errors import ensure_can_sign_in
from app.services.user_device_service import record_device

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login", auto_error=False)

# Singleton fake email client so tests can inspect .sent. This is the SAME
# object the email factory selects, so the Celery worker
# (notification_tasks._resolve_clients) and tests reaching in via this name
# all share one ``.sent`` buffer regardless of which path appended to it.
_fake_email_singleton = _email_factory.get_fake_singleton()

# Singleton fake push client — tests inspect .sent; real FCM HTTP v1 is
# a Sprint 4 follow-up (see app/integrations/push/factory.py).
from app.integrations.push.factory import get_fake_singleton as _push_fake_singleton

_fake_push_singleton = _push_fake_singleton()

# Redis client singleton
_redis_client: Redis | None = None


def get_redis() -> Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    return _redis_client


def get_token_store(redis: Redis = Depends(get_redis)) -> TokenStore:
    return RedisTokenStore(redis=redis)


def reset_fake_sms() -> None:
    """Clear the fake SMS singleton's sent messages (for test isolation)."""
    _termii_factory.get_fake_singleton().sent.clear()


def reset_fake_email() -> None:
    """Clear the fake email singleton's sent messages (for test isolation)."""
    _email_factory.reset_fake_singleton()


def reset_fake_push() -> None:
    """Clear the fake push singleton's sent messages (for test isolation)."""
    from app.integrations.push import factory as _push_factory

    _push_factory.reset_fake_singleton()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_sms_provider() -> SmsProvider:
    return _termii_factory.select_sms_client()


def get_email_provider() -> EmailProvider:
    return _email_factory.select_email_client()


def get_auth_service(
    db: Session = Depends(get_db),
    sms: SmsProvider = Depends(get_sms_provider),
    email: EmailProvider = Depends(get_email_provider),
    token_store: TokenStore = Depends(get_token_store),
    redis: Redis = Depends(get_redis),
) -> AuthService:
    # Lazy import to avoid pulling redis-asyncio types at module-import
    # time in callers that only need other helpers from this module.
    from app.services.token_revocation_service import TokenRevocationService

    return AuthService(
        db=db,
        sms=sms,
        email=email,
        token_store=token_store,
        revocation_svc=TokenRevocationService(redis=redis),
        redis=redis,
    )


async def get_current_token_claims(
    token: str | None = Depends(oauth2_scheme),
    redis: Redis = Depends(get_redis),
) -> dict:
    """Decode the bearer token + enforce the JWT-jti blocklist.

    Shared between ``get_current_user`` (the per-request auth gate) and
    ``/auth/logout`` (which needs the raw claims to know which jti to
    revoke). Centralising here means the blocklist check happens in
    exactly one place — adding more revocation hooks later (e.g.
    password reset → revoke all access tokens) only touches one site.

    Refresh-typed tokens are rejected: refresh tokens have a separate
    lifecycle and must hit ``/auth/refresh`` rather than any
    bearer-protected endpoint.

    Note: the ``tokens_revoked_at`` "logged-out-everywhere" check lives
    in ``get_current_user`` rather than here — it requires the User row
    which is loaded only one level deeper. /auth/logout uses
    ``get_current_token_claims`` (no user row needed) and is allowed
    to succeed even with a revoked-everywhere token: the worst case is
    a no-op revocation of an already-revoked jti.
    """
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "UNAUTHORIZED", "message": "Missing credentials"},
        )
    try:
        payload = decode_token(token)
    except PyJWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_TOKEN", "message": "Invalid or expired token"},
        )
    if payload.get("typ") == "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "INVALID_TOKEN",
                "message": "Refresh token cannot be used as access token",
            },
        )
    if payload.get("scope") is not None:
        # Purpose-scoped tokens (money-ops pin_token, pin_setup) are signed
        # with the same key and carry sub+jti, so without this check they
        # would pass as a full session. They are only valid in their own
        # header (X-Pin-Token / X-Pin-Setup-Token), never as a bearer.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_TOKEN", "message": "Invalid or expired token"},
        )
    jti = payload.get("jti")
    if jti:
        # Lazy import — avoids circular import in test bootstrap.
        from app.services.token_revocation_service import TokenRevocationService

        svc = TokenRevocationService(redis=redis)
        if await svc.is_revoked(jti):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "TOKEN_REVOKED", "message": "Token has been revoked"},
            )
    return payload


async def get_current_user(
    payload: dict = Depends(get_current_token_claims),
    db: Session = Depends(get_db),
    x_app_version: str | None = Header(default=None),
    x_app_platform: str | None = Header(default=None),
) -> User:
    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_TOKEN", "message": "Invalid token"},
        )
    try:
        user_uuid = UUID(user_id)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_TOKEN", "message": "Invalid token"},
        )
    user = db.query(User).filter(User.id == user_uuid).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "USER_NOT_FOUND", "message": "User not found"},
        )
    # AML Task 5a: a suspended or closed user cannot use any token, including
    # one minted after the suspension stamp. Checked before the revocation
    # stamp so the app gets the clear 403 instead of a bare TOKEN_REVOKED.
    ensure_can_sign_in(user)
    # Task 4.2: enforce "log me out everywhere". If the user's
    # ``tokens_revoked_at`` postdates this token's ``iat``, reject —
    # whether or not the specific jti is in the blocklist. Catches
    # tokens that were issued before a password change and whose
    # access TTL hasn't yet expired on its own.
    if token_issued_at_or_before(payload, user.tokens_revoked_at):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "TOKEN_REVOKED", "message": "Token has been revoked"},
        )
    # Task 6.1: a soft-deleted (or otherwise deactivated) user must not
    # be able to keep using a still-valid access token. The delete
    # endpoint also stamps ``tokens_revoked_at`` so the previous branch
    # catches the common case; this branch defends against a deactivated
    # user whose ``tokens_revoked_at`` somehow wasn't stamped (e.g. an
    # admin flips ``is_active`` directly in Sprint 8).
    if user.is_active is False:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "ACCOUNT_DISABLED", "message": "Account is disabled"},
        )
    # Finding (h): remember which app build this user is on (at most hourly,
    # best effort, never fails the request).
    record_last_seen(db, user, x_app_version, x_app_platform)
    # AML Task 6a: from here on this request's money rows carry the caller's
    # device, ip and build, and the app install is remembered (best effort).
    request_context.set_user(user.id)
    record_device(db, user.id, request_context.current())
    return user


def make_admin_session_store(redis: Redis) -> AdminSessionStore:
    """The one place the session limits are read from settings."""
    return AdminSessionStore(
        redis=redis,
        ttl_seconds=settings.ADMIN_SESSION_IDLE_SECONDS,
        absolute_seconds=settings.ADMIN_SESSION_ABSOLUTE_SECONDS,
        max_sessions=settings.ADMIN_MAX_SESSIONS,
    )


def get_admin_session_store(redis: Redis = Depends(get_redis)) -> AdminSessionStore:
    return make_admin_session_store(redis)


async def require_admin(
    request: Request = None,  # type: ignore[assignment]  # None only in direct unit calls
    admin_session: str | None = Cookie(default=None, alias=settings.ADMIN_SESSION_COOKIE_NAME),
    store: AdminSessionStore = Depends(get_admin_session_store),
    db: Session = Depends(get_db),
) -> AdminUser:
    """Authorize an admin endpoint via the opaque session cookie.

    401 when no/expired session; 403 when the admin row is disabled.
    Refreshes the sliding TTL on every successful call.
    """
    if not admin_session:
        raise HTTPException(
            status_code=401,
            detail={"code": "ADMIN_AUTH_REQUIRED", "message": "Admin auth required"},
        )
    data = await store.get(admin_session)
    if data is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ADMIN_SESSION_EXPIRED", "message": "Session expired"},
        )
    try:
        admin_uuid = UUID(data["admin_id"])
    except (TypeError, ValueError, KeyError):
        raise HTTPException(
            status_code=401,
            detail={"code": "ADMIN_SESSION_EXPIRED", "message": "Session expired"},
        )
    admin = db.query(AdminUser).filter(AdminUser.id == admin_uuid).first()
    if admin is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "ADMIN_SESSION_EXPIRED", "message": "Session expired"},
        )
    if admin.is_active is False:
        raise HTTPException(
            status_code=403,
            detail={"code": "ADMIN_DISABLED", "message": "Admin account disabled"},
        )
    await store.refresh(admin_session)
    if request is not None:
        # AdminContactMaskMiddleware reads this to decide whether the response
        # may carry customer emails and phones.
        request.state.admin_role = admin.role
    return admin


_DENIAL_AUDIT_PER_MINUTE = 5


async def _denials_this_minute(redis: Redis, admin_id: UUID, permission: str) -> int:
    """Count this admin's denials of one permission in the current minute (0 if Redis is down, so
    the denial is still audited rather than silently dropped)."""
    try:
        key = f"admin:deny:{admin_id}:{permission}:{int(time.time() // 60)}"
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, 120)
        return int(count)
    except Exception:  # noqa: BLE001
        return 0


def _forbidden(permission: str) -> HTTPException:
    return HTTPException(
        status_code=403,
        detail={
            "code": "ADMIN_FORBIDDEN",
            "message": "Your role does not allow this action",
            "details": {"permission": permission},
        },
    )


def require_permission(name: str):
    """Dependency factory: the signed-in admin must hold permission ``name``.

    Default deny: ``tests/api/test_admin_permissions.py`` walks every route under
    ``/admin`` and fails if one has no ``require_permission`` (or is on the short
    allow-list). The role is read from the database row on every call, so a role
    change or deactivation takes effect on the next request. A denial is recorded
    in the audit log and answered 403 ``ADMIN_FORBIDDEN`` naming the permission.
    """
    if name not in ALL_PERMISSIONS:
        raise ValueError(f"unknown admin permission: {name!r}")

    async def _require(
        request: Request,
        admin: AdminUser = Depends(require_admin),
        db: Session = Depends(get_db),
        redis: Redis = Depends(get_redis),
    ) -> AdminUser:
        if has_permission(admin.role, name):
            return admin
        # Each audit row takes the global chain lock, so an admin looping on a
        # forbidden call must not be able to queue up everyone else's writes:
        # per admin and permission, the first few denials a minute are logged,
        # then one "throttled" row, then nothing until the window rolls over.
        # Every distinct permission an admin probes is therefore always on
        # record; only the repeats are dropped. The call is denied either way.
        seen = await _denials_this_minute(redis, admin.id, name)
        if seen > _DENIAL_AUDIT_PER_MINUTE + 1:
            raise _forbidden(name)
        throttled = seen == _DENIAL_AUDIT_PER_MINUTE + 1
        try:
            AdminAuditService.record(
                db,
                actor=admin,
                action="admin.permission_denied",
                target_type="permission",
                target_id=name,
                after={"method": request.method, "path": request.url.path}
                | ({"throttled": True} if throttled else {}),
                request=request,
            )
            db.commit()
        except Exception:  # never let an audit failure turn a denial into an allow
            db.rollback()
            log.error("admin permission denial audit failed admin_id=%s", admin.id)
        raise _forbidden(name)

    _require.required_permission = name  # read by the route-walking test
    return _require


async def require_admin_csrf(
    request: Request,
    admin_csrf: str | None = Cookie(default=None, alias=settings.ADMIN_CSRF_COOKIE_NAME),
    admin_session: str | None = Cookie(default=None, alias=settings.ADMIN_SESSION_COOKIE_NAME),
    store: AdminSessionStore = Depends(get_admin_session_store),
) -> None:
    """CSRF check for admin write endpoints: the (non-httpOnly) csrf cookie, the
    ``X-CSRF-Token`` header AND the secret stored inside the server-side session
    must all be equal, so a token from one session is useless in another."""
    header = request.headers.get("X-CSRF-Token")
    # All three must be present and non-empty (explicit checks, no bool() cast of
    # request input: Semgrep nan-injection).
    ok = False
    if admin_csrf and header and admin_session:
        ok = hmac.compare_digest(header, admin_csrf)
    if ok:
        data = await store.get(admin_session)  # type: ignore[arg-type]
        ok = data is not None and hmac.compare_digest(str(data.get("csrf", "")), header or "")
    if not ok:
        raise HTTPException(
            status_code=403, detail={"code": "CSRF_FAILED", "message": "CSRF check failed"}
        )


def require_step_up(max_age_seconds: int = 300):
    """Dependency factory for high-risk admin routes: the admin must have proved
    a second factor within ``max_age_seconds`` (default 5 min). Otherwise 403
    ``STEP_UP_REQUIRED``; the console then asks for a code and calls
    ``POST /admin/2fa/step-up``. Put it after ``require_permission`` so the
    permission answer comes first."""

    async def _require(
        admin: AdminUser = Depends(require_admin),
        admin_session: str | None = Cookie(default=None, alias=settings.ADMIN_SESSION_COOKIE_NAME),
        store: AdminSessionStore = Depends(get_admin_session_store),
    ) -> AdminUser:
        data = await store.get(admin_session) if admin_session else None
        mfa_at = data.get("mfa_at") if data else None
        # ``mfa_at`` is written by the server (a float timestamp); anything else, a
        # missing, non-numeric or non-finite value, counts as "no recent proof".
        fresh = (
            isinstance(mfa_at, int | float)
            and not isinstance(mfa_at, bool)
            and math.isfinite(mfa_at)
            and store.now() - mfa_at <= max_age_seconds
        )
        if not fresh:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "STEP_UP_REQUIRED",
                    "message": "Confirm with your authenticator code to continue",
                    "details": {"max_age_seconds": max_age_seconds},
                },
            )
        return admin

    _require.step_up_max_age = max_age_seconds  # type: ignore[attr-defined]
    return _require


# --- Added by B5 (IdempotencyService + header guard) ---
from app.services.idempotency_service import IdempotencyService


def get_idempotency_service(redis: Redis = Depends(get_redis)) -> IdempotencyService:
    return IdempotencyService(redis=redis)


def require_idempotency_key(
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> str:
    if not idempotency_key:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "IDEMPOTENCY_KEY_REQUIRED",
                "message": "Idempotency-Key header required for this endpoint",
            },
        )
    return idempotency_key


# --- Added by B4 (PinService + pin token guard) ---
from app.services.pin_service import PinService


def get_pin_service(
    db: Session = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> PinService:
    return PinService(db=db, redis=redis)


async def require_pin_token(
    x_pin_token: str | None = Header(default=None, alias="X-Pin-Token"),
    user: User = Depends(get_current_user),
    claims: dict = Depends(get_current_token_claims),
    redis: Redis = Depends(get_redis),
) -> str:
    if not x_pin_token:
        raise HTTPException(
            status_code=401,
            detail={"code": "PIN_TOKEN_REQUIRED", "message": "Missing X-Pin-Token"},
        )
    try:
        payload = decode_token(x_pin_token)
    except PyJWTError:
        raise HTTPException(
            status_code=401,
            detail={"code": "INVALID_PIN_TOKEN", "message": "Invalid or expired PIN token"},
        )
    if payload.get("scope") != "money-ops" or payload.get("sub") != str(user.id):
        raise HTTPException(
            status_code=401,
            detail={"code": "INVALID_PIN_TOKEN", "message": "PIN token scope mismatch"},
        )
    # A token minted before a biometric sign in must not approve the first
    # payment after it: the PIN has to be entered again in THIS session. A
    # bearer with a bsid claim is blocked unless its own PIN-entered marker
    # exists (fail closed); a session without one is checked against the
    # unbound per-user block only.
    bsid = bsid_from_claims(claims)
    if bsid:
        blocked = not await redis.exists(bio_pay_ok_key(user.id, bsid))
    else:
        blocked = bool(await redis.exists(bio_pay_block_unbound_key(user.id)))
    if blocked:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "PIN_REQUIRED",
                "message": "Enter your PIN to approve your first payment after signing in",
            },
        )
    return x_pin_token


# --- Added by B6 (Paystack provider) ---
from app.integrations.paystack import factory as _paystack_factory
from app.integrations.paystack.base import PaymentProvider


def get_paystack_provider() -> PaymentProvider:
    return _paystack_factory.select_paystack_client()


def reset_fake_paystack() -> None:
    _paystack_factory.reset_fake_singleton()


# Back-compat shim for tests that import the singleton directly.
def __getattr__(name: str):  # pragma: no cover - import plumbing
    if name == "_fake_paystack_singleton":
        return _paystack_factory.get_fake_singleton()
    if name == "_fake_sms_singleton":
        return _termii_factory.get_fake_singleton()
    raise AttributeError(name)


# --- Added by B7 (wallet + transaction services) ---
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService


def get_wallet_service(db: Session = Depends(get_db)) -> WalletService:
    return WalletService(db=db)


def get_transaction_service(db: Session = Depends(get_db)) -> TransactionService:
    return TransactionService(db=db)


from app.services.virtual_account_service import VirtualAccountService


def get_virtual_account_service(
    db: Session = Depends(get_db),
    paystack: PaymentProvider = Depends(get_paystack_provider),
) -> VirtualAccountService:
    return VirtualAccountService(db=db, paystack=paystack)


# --- Sprint 3 · B4+B6: VTPass provider + BillService ---
from app.integrations.anchor.factory import select_anchor_client
from app.integrations.vtpass import factory as _vtpass_factory
from app.integrations.vtpass.base import BillProvider
from app.services.anchor_money_service import AnchorMoneyService
from app.services.bill_service import BillService


def get_vtpass_provider() -> BillProvider:
    return _vtpass_factory.select_vtpass_client()


def reset_fake_vtpass() -> None:
    _vtpass_factory.reset_fake_singleton()


def get_anchor_money_service(
    db: Session = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> AnchorMoneyService:
    return AnchorMoneyService(db, select_anchor_client(), redis)


def get_bill_service(
    db: Session = Depends(get_db),
    tx_svc: TransactionService = Depends(get_transaction_service),
    wallet_svc: WalletService = Depends(get_wallet_service),
    provider: BillProvider = Depends(get_vtpass_provider),
    redis: Redis = Depends(get_redis),
    anchor_money: AnchorMoneyService = Depends(get_anchor_money_service),
) -> BillService:
    # The Sogo client is chosen lazily inside purchase_gift_card, so a Sogo
    # misconfiguration cannot break the other bill endpoints.
    return BillService(
        db=db,
        tx_svc=tx_svc,
        wallet_svc=wallet_svc,
        provider=provider,
        redis=redis,
        anchor_money=anchor_money,
    )


# --- Sprint 4 · B15+B16: PushTokensService ---
from app.services.push_tokens_service import PushTokensService


def get_push_tokens_service(db: Session = Depends(get_db)) -> PushTokensService:
    return PushTokensService(db=db)


# --- Task A7: KycService (config / verify start+confirm / status / webhook) ---
from app.services.kyc_service import KycService


def get_kyc_service(db: Session = Depends(get_db)) -> KycService:
    return KycService(db=db)


# --- Sprint 5c · Task 3.2: AvatarService ---
from app.services.avatar_service import AvatarService


def get_avatar_service() -> AvatarService:
    return AvatarService(
        cloud_name=settings.CLOUDINARY_CLOUD_NAME,
        api_key=settings.CLOUDINARY_API_KEY,
        api_secret=settings.CLOUDINARY_API_SECRET,
    )


# --- Sprint 5c · Task 3.3: TokenRevocationService ---
from app.services.token_revocation_service import TokenRevocationService


def get_token_revocation_service(
    redis: Redis = Depends(get_redis),
) -> TokenRevocationService:
    return TokenRevocationService(redis=redis)


# --- Sprint 5d · B7: phone-only-auth gate enforcement ---
def require_full_auth_gates(user: User = Depends(get_current_user)) -> User:
    """Reject (403) any protected endpoint when the user has not yet passed
    all three auth gates: email_verified, is_phone_verified, pin_hash set.

    Soft mode (``AUTH_STRICT_GATES = False``): logs a warning + lets the
    request through. Use during the rollout window while mobile catches
    up to the new flows.
    Strict mode (``AUTH_STRICT_GATES = True``): hard reject with a
    ``VERIFICATION_REQUIRED`` 403 carrying ``which`` to tell mobile
    which gate failed.
    """
    missing: str | None = None
    if not user.email_verified:
        missing = "email"
    elif not user.is_phone_verified:
        missing = "phone"
    elif user.pin_hash is None:
        missing = "pin_setup"

    if missing is None:
        return user

    if settings.AUTH_STRICT_GATES:
        # ``which`` lives under ``details`` so the global error-handler
        # surfaces it on the wire. The handler in
        # ``app/middleware/error_handler.py`` projects ``detail`` to
        # ``{code, message, details}`` — anything outside those three
        # keys is dropped. Mobile reads ``error.details.which`` to route
        # to the right screen (email-verify / phone-verify / set-pin).
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "VERIFICATION_REQUIRED",
                "message": f"{missing} verification required",
                "details": {"which": missing},
            },
        )
    log.warning(
        "auth_gates: user %s missing %s but soft mode active — request allowed",
        user.id,
        missing,
    )
    return user


# --- Biometric unlock + payments ---
from app.services.biometric_service import BiometricService


def get_biometric_service(
    db: Session = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> BiometricService:
    return BiometricService(db=db, redis=redis, pin_service=PinService(db=db, redis=redis))


# --- New VTPass services: server-controlled availability ---
# Service id -> settings flag. Order is the order GET /bills/services returns.
SERVICE_FLAGS: dict[str, str] = {
    "showmax": "BILL_SHOWMAX_ENABLED",
    "waec": "BILL_WAEC_ENABLED",
    "jamb": "BILL_JAMB_ENABLED",
    "international_airtime": "BILL_INTL_AIRTIME_ENABLED",
    "gift_card": "BILL_GIFT_CARDS_ENABLED",
    "betting": "BILL_BETTING_ENABLED",
    "epin": "BILL_EPIN_ENABLED",
}


def enabled_services() -> list[str]:
    return [sid for sid, flag in SERVICE_FLAGS.items() if getattr(settings, flag)]


def ensure_service_enabled(service: str) -> None:
    """503 SERVICE_UNAVAILABLE while ``service`` is off. For routes whose
    service is only known from the request (e.g. POST /bills/education)."""
    if not getattr(settings, SERVICE_FLAGS[service]):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "SERVICE_UNAVAILABLE",
                "message": "This service is not available right now",
            },
        )


def require_service_enabled(service: str):
    """Dependency factory: 503 SERVICE_UNAVAILABLE while ``service`` is off.

    Gated by ``require_full_auth_gates`` so it also authenticates. Attach it
    ahead of any idempotency or debit work so a disabled service never
    touches the wallet."""

    def _dep(user: User = Depends(require_full_auth_gates)) -> User:
        ensure_service_enabled(service)
        return user

    return _dep


def get_gift_card_service(
    db: Session = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> GiftCardService:
    from app.integrations.sogo.factory import select_sogo_client

    return GiftCardService(db=db, redis=redis, sogo=select_sogo_client())


def get_betting_service(
    db: Session = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> BettingService:
    from app.integrations.sogo.factory import select_sogo_client

    return BettingService(db=db, redis=redis, sogo=select_sogo_client())


def get_epin_service(
    db: Session = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> EpinService:
    from app.integrations.sogo.factory import select_sogo_client

    return EpinService(db=db, redis=redis, sogo=select_sogo_client())


def get_p2p_recipient_service(
    db: Session = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> P2PRecipientService:
    return P2PRecipientService(db=db, redis=redis)


def get_bank_transfer_lookup_service(
    db: Session = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> BankTransferLookupService:
    return BankTransferLookupService(db, select_anchor_client(), redis)


def get_bank_suggest_service(
    db: Session = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> BankSuggestService:
    return BankSuggestService(db, select_anchor_client(), redis)


def get_money_request_service(
    db: Session = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> MoneyRequestService:
    return MoneyRequestService(db=db, redis=redis)


from app.services import app_version_gate as _app_version_gate


def require_supported_app(
    x_app_version: str | None = Header(default=None),
    x_app_platform: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> None:
    """Phase 7 L4: 426 APP_UPDATE_REQUIRED on money and account routes when the
    build in ``X-App-Version`` is below ``min_app_build_<platform>``. Off while
    the minimum is 0. Applied per route, never to auth, profile, catalog,
    history, admin or webhooks (N10)."""
    if not _app_version_gate.is_supported(db, x_app_version, x_app_platform):
        raise HTTPException(
            status_code=426,
            detail={
                "code": _app_version_gate.APP_UPDATE_REQUIRED_CODE,
                "message": _app_version_gate.APP_UPDATE_REQUIRED_MESSAGE,
            },
        )
