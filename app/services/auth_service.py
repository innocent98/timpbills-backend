import hmac
import secrets
import uuid as _uuid_mod
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from app.schemas.auth import PhoneVerifiedResponse, SetPinFirstTimeResponse

from app.core.config import settings
from app.core.logger import log
from app.core.redis_keys import bsid_from_claims
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password_async,
    hash_pin_async,
    password_needs_rehash,
    token_issued_at_or_before,
    verify_password_async,
    verify_pin_async,
)
from app.db.models.otp import OtpCode, OtpPurpose
from app.db.models.referral import Referral, ReferralStatus
from app.db.models.user import KycLevel, User
from app.integrations.base import SmsProvider
from app.integrations.email.base import EmailProvider
from app.schemas.auth import (
    AuthTokens,
    EmailVerifiedResponse,
    LoginRequest,
    LoginResponse,
    RegisterRequest,
    RegisterResponse,
    VerifyEmailOtpRequest,
    VerifyOtpRequest,
    VerifyOtpResponse,
)
from app.services.app_setting_service import AppSettingService
from app.services.biometric_revocation import delete_biometric_key
from app.services.referral_code import generate_referral_code
from app.services.token_revocation_service import TokenRevocationService
from app.services.token_store import (
    TokenStore,
    commit_rotation,
    load_grace_pair,
    revoked_since_rotation,
    stamp_tokens_revoked,
)
from app.services.user_access_errors import ensure_can_sign_in
from app.utils.email import normalize_email

_ACCESS_EXPIRE = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
_REFRESH_EXPIRE = timedelta(days=30)
REFRESH_TOKEN_TTL_SECONDS = int(_REFRESH_EXPIRE.total_seconds())


# Lazily built argon2 hash of a random throwaway secret. Register's
# USER_ALREADY_EXISTS paths verify against it so every 409 costs one
# password verify, the same as the resumable branch: timing must not show
# which collisions belong to a pending signup.
_dummy_password_hash: str | None = None


async def _get_dummy_password_hash() -> str:
    global _dummy_password_hash
    if _dummy_password_hash is None:
        _dummy_password_hash = await hash_password_async(secrets.token_urlsafe(32))
    return _dummy_password_hash


async def _equalize_password_timing(password: str) -> None:
    """Spend one password verify on a hash that never matches."""
    await verify_password_async(password, await _get_dummy_password_hash())


class OtpCooldownActive(Exception):
    """The most recent OTP for this (user, purpose) is younger than
    ``OTP_RESEND_COOLDOWN_SECONDS``."""


class OtpDailyCapExceeded(Exception):
    """The user has already received ``OTP_RESEND_DAILY_CAP`` OTPs today
    (UTC) across all purposes."""


def _check_otp_cooldown(db, *, user_id, purpose) -> None:
    """Raise if a resend would violate cooldown or daily cap.

    Call from every OTP-emitting code path that could be triggered by a
    user-controlled request: send_email_otp, send_phone_otp, register,
    forgot_password, the inline /auth/login phone-OTP send.

    Two independent gates:
    - **Cooldown** — the latest OTP for this exact (user, purpose) pair
      must be older than ``OTP_RESEND_COOLDOWN_SECONDS``. Defends against
      a single user rapid-tap-spamming a single OTP purpose.
    - **Daily cap** — the user must not have received more than
      ``OTP_RESEND_DAILY_CAP`` OTPs today UTC across ALL purposes. Defends
      against SMS-bombing a phone via cross-purpose rotation (register
      → forgot-password → phone-verify → ...).
    """
    now = datetime.now(UTC)

    # Cooldown — latest OTP for this purpose must be older than the window.
    latest = (
        db.query(OtpCode)
        .filter(OtpCode.user_id == user_id, OtpCode.purpose == purpose)
        .order_by(OtpCode.created_at.desc())
        .first()
    )
    if latest is not None:
        created = latest.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if (now - created).total_seconds() < settings.OTP_RESEND_COOLDOWN_SECONDS:
            raise OtpCooldownActive()

    # Daily cap — count OTPs (ANY purpose) for this user since UTC midnight.
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    count = (
        db.query(OtpCode)
        .filter(OtpCode.user_id == user_id, OtpCode.created_at >= midnight)
        .count()
    )
    if count >= settings.OTP_RESEND_DAILY_CAP:
        raise OtpDailyCapExceeded()


def _ensure_aware_utc(dt: datetime) -> datetime:
    """Normalize a datetime to timezone-aware UTC.

    SQLite (used in tests) strips tzinfo on round-trip even with
    DateTime(timezone=True); Postgres preserves it. This helper lets the same
    comparison code work against both backends.
    """
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _is_expired(expires_at: datetime) -> bool:
    return datetime.now(UTC) > _ensure_aware_utc(expires_at)


def _short_display_name(full_name: str) -> str:
    """Mask a user's name for visibility in referral feeds + push copy.

    ``"Tobi Adebayo"`` → ``"Tobi A."``  /  ``"Solo"`` → ``"Solo"``.
    Never exposes email / phone / surname — addresses spec §4.3
    "Mask referee PII"."""
    if not full_name:
        return "Friend"
    parts = full_name.strip().split()
    if not parts:
        return "Friend"
    first = parts[0]
    if len(parts) == 1:
        return first
    last_initial = parts[-1][:1].upper()
    return f"{first} {last_initial}."


def _issue_token_pair(user_id: str, bsid: str | None = None) -> tuple[AuthTokens, str]:
    """Return (AuthTokens, jti) so callers can persist the jti.

    ``bsid`` (biometric sign-in session id) is stamped on both tokens."""
    jti = uuid4().hex
    access = create_access_token(
        subject=user_id,
        expires_in=_ACCESS_EXPIRE,
        extra={"bsid": bsid} if bsid else None,
    )
    refresh = create_refresh_token(
        subject=user_id, jti=jti, expires_in=_REFRESH_EXPIRE, bsid=bsid
    )
    tokens = AuthTokens(
        access_token=access,
        refresh_token=refresh,
        expires_in=int(_ACCESS_EXPIRE.total_seconds()),
    )
    return tokens, jti


class AuthService:
    def __init__(
        self,
        *,
        db: Session,
        sms: SmsProvider,
        email: EmailProvider,
        token_store: TokenStore,
        revocation_svc: TokenRevocationService | None = None,
        redis: "Redis | None" = None,
    ) -> None:
        self._db = db
        self._sms = sms
        self._email = email
        self._tokens: TokenStore = token_store
        # Optional — older unit tests construct AuthService directly with
        # only the four core deps. When None, the JWT-jti blocklist check
        # in refresh() is skipped (rotation + RedisTokenStore still cover
        # the standard happy path). Production wiring in deps.py always
        # injects the real service.
        self._revocation_svc = revocation_svc
        # Sprint 5c · Task 5.1: Redis is required only by the phone-change
        # flow (short-lived OTP keyed by request_id). Older tests construct
        # AuthService without redis; those flows do not exercise the phone
        # change methods so we keep the param optional and raise a clear
        # error if a flow that needs redis is invoked without one.
        self._redis = redis

    async def _send_otp_sms(
        self, *, phone: str, code: str, user_id: UUID | None,
    ) -> None:
        """Send an OTP SMS via the SMS provider and audit-log the send.

        Single funnel for every OTP-SMS site (register, send_phone_otp,
        the inline /login phone OTP, request_phone_change, forgot_password)
        so the notification_logs audit row is written in exactly one place.

        Best-effort logging: the audit write is wrapped so a logging failure
        can never break OTP delivery. The actual ``send_otp`` call is NOT
        caught here — callers depend on its existing raise/return behaviour
        (e.g. nothing currently catches it, and we must not change that).
        Termii's ``message_id`` is stored as ``provider_reference`` so the
        delivery-report webhook can later mark the row delivered or failed.
        """
        from app.db.models.notification_log import NotificationChannel
        from app.services.notification_log_service import NotificationLogService

        log_row = None
        try:
            log_row = NotificationLogService(db=self._db).record_pending(
                user_id=user_id, event="otp",
                channel=NotificationChannel.sms, provider="termii",
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("auth: otp log record_pending failed err=%s", exc)

        try:
            message_id = await self._sms.send_otp(phone=phone, code=code)
        except Exception as exc:
            if log_row is not None:
                try:
                    NotificationLogService(db=self._db).mark_failed(
                        log_row, error=str(exc),
                    )
                except Exception as log_exc:  # noqa: BLE001
                    log.warning("auth: otp log mark_failed failed err=%s", log_exc)
            raise

        if log_row is not None:
            try:
                NotificationLogService(db=self._db).mark_sent(
                    log_row, provider_reference=message_id,
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("auth: otp log mark_sent failed err=%s", exc)

    async def _send_password_reset_email(
        self, *, to: str, code: str, user_id: UUID,
    ) -> None:
        """Email a password-reset OTP and audit-log the send.

        Email twin of ``_send_otp_sms`` (same pending → sent/failed row,
        event ``otp``, channel email, provider resend). Re-raises a send
        failure so ``forgot_password`` can decide whether any channel landed.
        """
        from app.db.models.notification_log import NotificationChannel
        from app.integrations.email.templates.password_reset_otp import (
            SUBJECT,
            render_password_reset_otp,
        )
        from app.services.notification_log_service import NotificationLogService

        log_row = None
        try:
            log_row = NotificationLogService(db=self._db).record_pending(
                user_id=user_id, event="otp",
                channel=NotificationChannel.email, provider="resend",
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("auth: otp email log record_pending failed err=%s", exc)

        html, text = render_password_reset_otp(code=code)
        try:
            await self._email.send_text(to=to, subject=SUBJECT, html=html, text=text)
        except Exception as exc:
            if log_row is not None:
                try:
                    NotificationLogService(db=self._db).mark_failed(
                        log_row, error=str(exc),
                    )
                except Exception as log_exc:  # noqa: BLE001
                    log.warning("auth: otp email log mark_failed failed err=%s", log_exc)
            raise

        if log_row is not None:
            try:
                NotificationLogService(db=self._db).mark_sent(log_row)
            except Exception as exc:  # noqa: BLE001
                log.warning("auth: otp email log mark_sent failed err=%s", exc)

    async def register(self, req: RegisterRequest) -> RegisterResponse:
        """Phase A: register the user and emit ONLY the email OTP.

        The phone OTP is NOT sent here — it is sent lazily once the phone
        gate becomes active (after email verification, in
        ``verify_email_otp``), mirroring how ``login`` sends the phone OTP
        inline when phone is the first unverified gate. Sending it at
        registration wasted/expired an SMS before the user reached the
        phone step.

        No tokens issued — they come after both verifications + pin/set
        under the phone-only-auth plan (B8 → B9 → B10 → B11).

        Sprint 5c · Task 6.1 re-registration block still applies: phone
        and email are checked *separately* (instead of a single OR clause)
        so mobile can render a precise hint — PHONE_RECENTLY_DELETED vs
        EMAIL_RECENTLY_DELETED. Phone is checked first because it's the
        harder identifier to change.
        """
        # B8: normalise the phone to E.164 BEFORE the uniqueness check so
        # ``08012345678`` and ``+2348012345678`` collide as expected. A
        # malformed phone surfaces as 400 INVALID_PHONE_FORMAT at the
        # endpoint (mapped from this ValueError).
        from app.utils.phone import InvalidPhoneFormat, normalize_to_e164
        try:
            phone = normalize_to_e164(req.phone)
        except InvalidPhoneFormat:
            raise ValueError("INVALID_PHONE_FORMAT")

        # Defense-in-depth: the schema already normalises email case, but
        # non-schema callers (scripts, migrations, internal flows) also land
        # here — canonicalise so the uniqueness check + stored value are
        # case-insensitive regardless of entry point.
        email = normalize_email(req.email)

        thirty_days_ago = datetime.now(UTC) - timedelta(days=30)

        existing_phone = (
            self._db.query(User).filter(User.phone == phone).first()
        )
        if existing_phone is not None:
            if (
                existing_phone.deleted_at is not None
                and _ensure_aware_utc(existing_phone.deleted_at) > thirty_days_ago
            ):
                raise ValueError("PHONE_RECENTLY_DELETED")
            if await self._can_resume_signup(
                existing_phone, email=email, password=req.password,
            ):
                return await self._resume_signup(
                    existing_phone, raw_referral_code=req.referral_code,
                )
            raise ValueError("USER_ALREADY_EXISTS")

        existing_email = (
            self._db.query(User).filter(User.email == email).first()
        )
        if existing_email is not None:
            if (
                existing_email.deleted_at is not None
                and _ensure_aware_utc(existing_email.deleted_at) > thirty_days_ago
            ):
                raise ValueError("EMAIL_RECENTLY_DELETED")
            await _equalize_password_timing(req.password)
            raise ValueError("USER_ALREADY_EXISTS")

        # Eager referral-code generation (spec §5.1 + B1 decision #3):
        # call the helper with a real DB-backed `code_exists` so collisions
        # are caught before INSERT rather than via a failed unique-index.
        # The ORM-level `default=` on the column is kept as a backstop.
        new_code = generate_referral_code(
            code_exists=lambda c: self._db.query(User)
            .filter(User.referral_code == c)
            .first()
            is not None,
        )

        user = User(
            phone=phone,
            email=email,
            full_name=req.full_name,
            password_hash=await hash_password_async(req.password),
            kyc_level=KycLevel.tier_0,
            referral_code=new_code,
        )
        self._db.add(user)
        self._db.flush()

        # Process incoming referral_code (spec §5.2). All failure paths
        # are silent — the user is registered regardless. The bool result
        # is surfaced in RegisterResponse so mobile can soft-fail-toast
        # when a code was sent but dropped (B4).
        referred_by = self._maybe_attribute_referral(
            referee=user, raw_code=req.referral_code,
        )

        # Email OTP only. First-send, so no cooldown check (the cooldown
        # helper exists for resend paths, not the initial register
        # emission). The phone OTP is deferred to verify_email_otp, where
        # the phone gate becomes active.
        #
        # The user row is committed together with the OTP row BEFORE the
        # send. If the send fails, the helper drops the unsent OTP row and
        # raises OTP_SEND_FAILED (503); the user row stays, and a retry of
        # register with the same email, phone and password resumes it via
        # ``_resume_signup`` instead of answering USER_ALREADY_EXISTS.
        await self._mint_and_send_signup_email_otp(user)

        return RegisterResponse(
            user_id=str(user.id),
            email=user.email,
            phone=user.phone,
            referred_by=referred_by,
            next_action="verify_email_and_phone",
            email_otp_sent=True,
        )

    async def _can_resume_signup(
        self, user: User, *, email: str, password: str,
    ) -> bool:
        """True when a register retry may resume ``user``'s signup.

        Only an account that never got past the first gate qualifies: live,
        email unverified, phone unverified, no PIN. The retry must carry the
        same email (the phone already matched) AND the same password, so a
        third party who knows someone's email and phone cannot take over a
        pending signup or learn anything new: every other case still answers
        USER_ALREADY_EXISTS exactly as before.

        Every branch runs exactly one password verify (a dummy one when the
        account is not resumable), so response timing does not reveal which
        email is linked to a pending signup's phone.
        """
        if (
            user.deleted_at is not None
            or not user.is_active
            or user.email_verified
            or user.is_phone_verified
            or user.pin_hash is not None
            or user.email != email
        ):
            await _equalize_password_timing(password)
            return False
        return await verify_password_async(password, user.password_hash)

    async def _resume_signup(
        self, user: User, *, raw_referral_code: str | None,
    ) -> RegisterResponse:
        """Answer a register retry for a half registered account.

        Sends a fresh email OTP, subject to the same cooldown / daily cap as
        every resend path. A cooldown block means a code went out moments
        ago and is still valid, so we answer normally with
        ``email_otp_sent=False`` (mobile shows the countdown). A send failure
        raises OTP_SEND_FAILED like the first attempt. The original name and
        password are kept; a referral code is attributed only if none was.
        """
        self._maybe_attribute_referral(referee=user, raw_code=raw_referral_code)
        self._db.commit()
        referred_by = user.referred_by_user_id is not None

        try:
            _check_otp_cooldown(
                self._db, user_id=user.id, purpose=OtpPurpose.email_verification,
            )
        except (OtpCooldownActive, OtpDailyCapExceeded):
            email_otp_sent = False
        else:
            await self._mint_and_send_signup_email_otp(user)
            email_otp_sent = True

        log.info("auth: register resumed half registered user=%s", user.id)
        return RegisterResponse(
            user_id=str(user.id),
            email=user.email,
            phone=user.phone,
            referred_by=referred_by,
            next_action="verify_email_and_phone",
            email_otp_sent=email_otp_sent,
        )

    async def _mint_and_send_signup_email_otp(self, user: User) -> None:
        """Mint an email_verification OTP and email it, failing cleanly.

        Used by register (fresh and resumed) and the public email resend.
        The OTP row is committed before the send so a code is never emailed
        without a row to check it against. On a send failure the row is
        dropped (a code that never left must not hold the resend cooldown)
        and ``ValueError("OTP_SEND_FAILED")`` is raised, which the route maps
        to a retryable 503 instead of a 500.
        """
        code = f"{secrets.randbelow(1_000_000):06d}"
        otp = OtpCode(
            user_id=user.id,
            email=user.email,
            code_hash=await hash_pin_async(code),
            purpose=OtpPurpose.email_verification,
            expires_at=datetime.now(UTC) + timedelta(minutes=settings.OTP_EXPIRE_MINUTES),
        )
        self._db.add(otp)
        self._db.commit()
        try:
            await self._email.send_otp(to=user.email, code=code)
        except Exception as exc:
            log.warning(
                "auth: signup email OTP send failed user=%s err=%s", user.id, exc,
            )
            self._drop_unsent_otp(otp)
            raise ValueError("OTP_SEND_FAILED") from exc

    def _drop_unsent_otp(self, otp: OtpCode) -> None:
        """Delete an OTP row whose code never reached the user.

        Best effort: a failure here is logged, never raised, so it cannot
        mask the send failure the caller is already handling.
        """
        try:
            self._db.delete(otp)
            self._db.commit()
        except Exception as exc:  # noqa: BLE001
            self._db.rollback()
            log.warning("auth: dropping unsent OTP row failed err=%s", exc)

    # ── Referral attribution (Sprint 5b/B3) ──────────────────────────────

    def _maybe_attribute_referral(
        self, *, referee: User, raw_code: str | None
    ) -> bool:
        """Look up a referral code at signup; attribute on success; stay
        silent on failure (spec §5.2 / §6).

        Validations (any failure → no row, no error to client):
          * killswitch (``REFERRAL_ENABLED``) is true
          * referrer found by case-insensitive code match
          * referrer is active
          * referrer is not the signing-up user (covers ``my-own-code``)
          * no existing ``referrals`` row for this referee yet
        On success: set ``user.referred_by_user_id`` + INSERT a
        ``referrals`` row in ``pending`` status, and fire a
        ``referrer_signup_notified`` push to the referrer (fire-and-forget
        via the notification Celery task; failure is swallowed).

        Returns ``True`` iff a ``referrals`` row was created (B4 — lets
        the register response signal attribution success/failure to
        mobile). Returns ``False`` for every silent-drop branch."""
        if not raw_code:
            return False

        # Killswitch — if referrals are disabled, ignore the field entirely.
        # AppSettingService TTL=0 because each register call is a fresh
        # request; we want a live read, not a cached one.
        try:
            settings_svc = AppSettingService(db=self._db, ttl_seconds=0)
            if not settings_svc.get_bool("REFERRAL_ENABLED", default=True):
                return False
        except Exception as exc:  # noqa: BLE001
            log.warning("referral attribution: settings read failed: %s", exc)
            return False

        code = raw_code.strip().upper()
        if not code:
            return False

        # Case-insensitive lookup (codes are uppercased on write + on read).
        referrer = (
            self._db.query(User)
            .filter(User.referral_code == code)
            .first()
        )
        if referrer is None:
            return False
        if not referrer.is_active:
            return False
        if referrer.id == referee.id:
            return False

        # Idempotency: a referrals row may already exist (re-register
        # attempts shouldn't happen because the duplicate check above
        # bails, but be defensive).
        existing_row = (
            self._db.query(Referral)
            .filter(Referral.referee_user_id == referee.id)
            .first()
        )
        if existing_row is not None:
            return False

        referee.referred_by_user_id = referrer.id
        row = Referral(
            referrer_user_id=referrer.id,
            referee_user_id=referee.id,
            code_used=code,
            status=ReferralStatus.pending,
        )
        self._db.add(row)
        self._db.flush()

        # Fire-and-forget push to the referrer. We deliberately don't
        # block the register response on push delivery. If dispatch_delay
        # is unavailable (test harness without Celery loaded — shouldn't
        # happen but be defensive), swallow.
        try:
            from app.services.notification_service import NotificationEvent
            from app.workers.tasks.notification_tasks import dispatch_delay

            referee_display = _short_display_name(referee.full_name)
            dispatch_delay(
                user_id=str(referrer.id),
                user_email=referrer.email,
                event=NotificationEvent.referrer_signup_notified,
                context={
                    "referee_display_name": referee_display,
                    "reference": str(row.id),
                },
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "referral attribution: push enqueue failed referrer=%s err=%s",
                referrer.id, exc,
            )

        return True

    async def send_email_otp(self, email: str) -> None:
        """Re-send an email OTP for the given address (e.g. resend during countdown)."""
        email = normalize_email(email)
        user = self._db.query(User).filter(User.email == email).first()
        if not user:
            raise ValueError("USER_NOT_FOUND")

        if user.email_verified:
            raise ValueError("EMAIL_ALREADY_VERIFIED")

        await self._mint_and_send_signup_email_otp(user)

    async def verify_email_otp(self, req: VerifyEmailOtpRequest) -> EmailVerifiedResponse:
        email = normalize_email(req.email)
        user = self._db.query(User).filter(User.email == email).first()
        if not user:
            raise ValueError("USER_NOT_FOUND")

        otp = (
            self._db.query(OtpCode)
            .filter(
                OtpCode.user_id == user.id,
                OtpCode.purpose == OtpPurpose.email_verification,
                OtpCode.used_at.is_(None),
            )
            .order_by(OtpCode.created_at.desc())
            .first()
        )
        if not otp:
            raise ValueError("NO_ACTIVE_OTP")

        if _is_expired(otp.expires_at):
            raise ValueError("OTP_EXPIRED")

        if otp.attempts >= 3:
            raise ValueError("OTP_ATTEMPTS_EXCEEDED")

        if not await verify_pin_async(req.code, otp.code_hash):
            otp.attempts += 1
            self._db.commit()
            raise ValueError("INVALID_OTP")

        otp.used_at = datetime.now(UTC)
        user.email_verified = True
        self._db.commit()

        # B9: route the response on remaining gates.
        #   - phone not verified  → mobile bounces to the phone-OTP screen
        #   - phone verified, no PIN → emit a scoped pin_setup_token so the
        #     /auth/pin/set endpoint accepts it (mobile is not yet
        #     authenticated; we cannot issue access tokens until the PIN
        #     is set).
        #   - phone verified + PIN already set (existing-user migration
        #     path) → all three gates pass; issue the regular token pair.
        if not user.is_phone_verified:
            # The phone gate just became active — send the phone OTP now
            # (deferred from register). Shared with login() / the public
            # resend via _mint_and_send_phone_otp: keyed on the cooldown /
            # daily-cap helper so a caller can't bypass the resend window,
            # and a block is reflected via ``phone_otp_sent=False`` (mobile
            # then shows the existing-OTP countdown instead of a "we just
            # sent it" toast).
            phone_otp_sent = await self._mint_and_send_phone_otp(user)
            return EmailVerifiedResponse(
                email_verified=True,
                phone_verified=False,
                pin_set=user.pin_hash is not None,
                next_action="phone_verification_required",
                phone_otp_sent=phone_otp_sent,
            )

        if user.pin_hash is None:
            from app.core.security import create_pin_setup_token
            ensure_can_sign_in(user)  # AML Task 5a: no setup token for a held user
            token = create_pin_setup_token(user_id=str(user.id))
            return EmailVerifiedResponse(
                email_verified=True,
                phone_verified=True,
                pin_set=False,
                next_action="pin_setup_required",
                pin_setup_token=token,
            )

        ensure_can_sign_in(user)  # AML Task 5a: no token for a suspended user
        tokens, jti = _issue_token_pair(str(user.id))
        await self._tokens.save(
            user_id=str(user.id), jti=jti, ttl_seconds=REFRESH_TOKEN_TTL_SECONDS,
        )
        return EmailVerifiedResponse(
            email_verified=True,
            phone_verified=True,
            pin_set=True,
            next_action="tokens_issued",
            tokens=tokens,
        )

    async def verify_phone_otp_unauthed(
        self, *, phone: str, code: str,
    ) -> "PhoneVerifiedResponse":
        """Public phone verification used during signup + existing-user migration.

        Distinct from ``verify_phone_otp`` (authed) which targets the
        tier_1 upgrade flow within an active session. This unauth variant
        mirrors ``verify_email_otp``'s next_action shape — emits a scoped
        ``pin_setup_token`` when email is verified but the PIN is not yet
        set; issues a full token pair when all three gates pass.
        """
        from app.core.security import create_pin_setup_token
        from app.schemas.auth import PhoneVerifiedResponse
        from app.utils.phone import InvalidPhoneFormat, normalize_to_e164

        try:
            phone = normalize_to_e164(phone)
        except InvalidPhoneFormat:
            raise ValueError("INVALID_PHONE_FORMAT")

        user = self._db.query(User).filter(User.phone == phone).first()
        if not user:
            raise ValueError("USER_NOT_FOUND")

        otp = (
            self._db.query(OtpCode)
            .filter(
                OtpCode.user_id == user.id,
                OtpCode.purpose == OtpPurpose.phone_verification,
                OtpCode.used_at.is_(None),
            )
            .order_by(OtpCode.created_at.desc())
            .first()
        )
        if not otp:
            raise ValueError("NO_ACTIVE_OTP")
        if _is_expired(otp.expires_at):
            raise ValueError("OTP_EXPIRED")
        if otp.attempts >= 3:
            raise ValueError("OTP_ATTEMPTS_EXCEEDED")
        if not await verify_pin_async(code, otp.code_hash):
            otp.attempts += 1
            self._db.commit()
            raise ValueError("INVALID_OTP")

        otp.used_at = datetime.now(UTC)
        user.is_phone_verified = True
        user.kyc_level = KycLevel.tier_1
        self._db.commit()

        # B10: symmetric routing to /email/verify (B9).
        #   - email not verified  → bounce mobile to the email-OTP screen.
        #   - email verified, no PIN → emit scoped pin_setup_token so the
        #     /auth/pin/set endpoint (post-B11) accepts the unauth caller.
        #   - email verified + PIN set (existing-user migration) → all
        #     three gates pass; issue the regular token pair.
        if not user.email_verified:
            return PhoneVerifiedResponse(
                email_verified=False,
                phone_verified=True,
                pin_set=user.pin_hash is not None,
                next_action="email_verification_required",
            )
        if user.pin_hash is None:
            ensure_can_sign_in(user)  # AML Task 5a: no setup token for a held user
            return PhoneVerifiedResponse(
                email_verified=True,
                phone_verified=True,
                pin_set=False,
                next_action="pin_setup_required",
                pin_setup_token=create_pin_setup_token(user_id=str(user.id)),
            )
        ensure_can_sign_in(user)  # AML Task 5a: no token for a suspended user
        tokens, jti = _issue_token_pair(str(user.id))
        await self._tokens.save(
            user_id=str(user.id), jti=jti, ttl_seconds=REFRESH_TOKEN_TTL_SECONDS,
        )
        return PhoneVerifiedResponse(
            email_verified=True,
            phone_verified=True,
            pin_set=True,
            next_action="tokens_issued",
            tokens=tokens,
        )

    async def resend_phone_otp_unauthed(self, phone: str) -> dict:
        """Public phone-OTP resend used during signup (no tokens yet).

        Distinct from ``send_phone_otp`` (authed, in-session Tier 1 upgrade).
        Mobile posts the bare phone before any access token exists, so this
        route is unauthenticated. The actual send goes through the shared
        ``_mint_and_send_phone_otp`` helper, which is keyed on the same
        cooldown / daily-cap gate every OTP path uses — a rapid-tap caller
        can't bypass the resend window. A blocked send is reflected via
        ``phone_otp_sent=False`` rather than an error (mobile then shows the
        existing-OTP countdown).
        """
        from app.utils.phone import InvalidPhoneFormat, normalize_to_e164

        try:
            phone = normalize_to_e164(phone)
        except InvalidPhoneFormat:
            raise ValueError("INVALID_PHONE_FORMAT")

        user = self._db.query(User).filter(User.phone == phone).first()
        if not user:
            raise ValueError("USER_NOT_FOUND")
        if user.is_phone_verified:
            raise ValueError("PHONE_ALREADY_VERIFIED")

        # Explicit resend: a provider failure is reported as a retryable
        # 503 OTP_SEND_FAILED rather than ``phone_otp_sent=False`` (which
        # mobile reads as "cooldown, a code is already on its way").
        phone_otp_sent = await self._mint_and_send_phone_otp(
            user, raise_on_send_failure=True,
        )
        return {"phone_otp_sent": phone_otp_sent}

    async def _mint_and_send_phone_otp(
        self, user: User, *, raise_on_send_failure: bool = False,
    ) -> bool:
        """Mint a phone_verification OTP for ``user`` and SMS it.

        Shared by the lazy inline sends in ``verify_email_otp`` / ``login``
        and by the public ``resend_phone_otp_unauthed``. Keyed on the
        cooldown / daily-cap helper so no caller can bypass the resend
        window; a cooldown or daily-cap block is swallowed and reflected in
        the return value (``False``) rather than raised — every caller maps
        that onto a ``phone_otp_sent=False`` response so mobile shows the
        existing-OTP countdown instead of a "we just sent it" toast.
        """
        phone_otp_sent = False
        try:
            _check_otp_cooldown(
                self._db,
                user_id=user.id,
                purpose=OtpPurpose.phone_verification,
            )
            code = f"{secrets.randbelow(1_000_000):06d}"
            otp = OtpCode(
                user_id=user.id, phone=user.phone,
                code_hash=await hash_pin_async(code),
                purpose=OtpPurpose.phone_verification,
                expires_at=datetime.now(UTC) + timedelta(minutes=settings.OTP_EXPIRE_MINUTES),
            )
            self._db.add(otp)
            self._db.commit()
            try:
                await self._send_otp_sms(
                    phone=user.phone, code=code, user_id=user.id,
                )
            except Exception as exc:
                # Drop the unsent row so a retry is not held by the cooldown.
                # The inline callers (verify_email_otp, login) have already
                # committed state, so a provider error must not become a
                # 500 there: they get phone_otp_sent=False and mobile offers
                # resend. The explicit resend asks for a retryable error.
                log.warning(
                    "auth: phone OTP SMS send failed user=%s err=%s", user.id, exc,
                )
                self._drop_unsent_otp(otp)
                if raise_on_send_failure:
                    raise ValueError("OTP_SEND_FAILED") from exc
            else:
                phone_otp_sent = True
        except (OtpCooldownActive, OtpDailyCapExceeded):
            pass
        return phone_otp_sent

    async def _mint_and_send_email_otp(self, user: User) -> bool:
        """Mint an email_verification OTP for ``user`` and email it.

        Symmetric to ``_mint_and_send_phone_otp`` — used by the inline send
        on the /login email gate (a returning, email-unverified user logs in;
        we dispatch a fresh code so the client can go straight to the
        verify-email screen). Keyed on the same cooldown / daily-cap helper
        every OTP path uses, so a rapid-tap /login caller can't bypass the
        resend window; a block is swallowed and reflected in the return
        value (``False``) rather than raised.

        Unlike the phone helper this also swallows any *unexpected* send-path
        error (log + return ``False``): the email gate is a mid-login side
        effect and must never turn a successful credential check into a 500.
        The caller maps the return onto ``email_otp_sent`` so mobile shows
        the existing-OTP countdown instead of a "we just sent it" toast.
        """
        email_otp_sent = False
        try:
            _check_otp_cooldown(
                self._db,
                user_id=user.id,
                purpose=OtpPurpose.email_verification,
            )
        except (OtpCooldownActive, OtpDailyCapExceeded):
            return False
        try:
            await self._mint_and_send_signup_email_otp(user)
            email_otp_sent = True
        except ValueError:
            # Already logged, and the unsent row dropped, by the helper.
            pass
        except Exception as exc:  # noqa: BLE001
            log.warning("auth: inline login email OTP send failed err=%s", exc)
        return email_otp_sent

    async def send_phone_otp(self, user_id: UUID) -> None:
        """Send a phone OTP for an authenticated user (on-demand upgrade to Tier 1)."""
        user = self._db.query(User).filter(User.id == user_id).first()
        if not user:
            raise ValueError("USER_NOT_FOUND")

        if user.is_phone_verified:
            raise ValueError("PHONE_ALREADY_VERIFIED")

        code = f"{secrets.randbelow(1_000_000):06d}"
        otp = OtpCode(
            user_id=user.id,
            phone=user.phone,
            code_hash=await hash_pin_async(code),
            purpose=OtpPurpose.phone_verification,
            expires_at=datetime.now(UTC) + timedelta(minutes=settings.OTP_EXPIRE_MINUTES),
        )
        self._db.add(otp)
        self._db.commit()

        await self._send_otp_sms(phone=user.phone, code=code, user_id=user.id)

    async def verify_phone_otp(self, user_id: UUID, code: str) -> VerifyOtpResponse:
        """Verify phone OTP for an authenticated user and upgrade to Tier 1."""
        user = self._db.query(User).filter(User.id == user_id).first()
        if not user:
            raise ValueError("USER_NOT_FOUND")

        otp = (
            self._db.query(OtpCode)
            .filter(
                OtpCode.user_id == user.id,
                OtpCode.purpose == OtpPurpose.phone_verification,
                OtpCode.used_at.is_(None),
            )
            .order_by(OtpCode.created_at.desc())
            .first()
        )
        if not otp:
            raise ValueError("NO_ACTIVE_OTP")

        if _is_expired(otp.expires_at):
            raise ValueError("OTP_EXPIRED")

        if otp.attempts >= 3:
            raise ValueError("OTP_ATTEMPTS_EXCEEDED")

        if not await verify_pin_async(code, otp.code_hash):
            otp.attempts += 1
            self._db.commit()
            raise ValueError("INVALID_OTP")

        otp.used_at = datetime.now(UTC)
        user.kyc_level = KycLevel.tier_1
        user.is_phone_verified = True
        self._db.commit()

        ensure_can_sign_in(user)  # AML Task 5a: no token for a suspended user
        tokens, jti = _issue_token_pair(str(user.id))
        await self._tokens.save(user_id=str(user.id), jti=jti, ttl_seconds=REFRESH_TOKEN_TTL_SECONDS)
        return VerifyOtpResponse(tokens=tokens, pin_set=user.pin_hash is not None)

    # ---------------------------------------------------------------------------
    # Legacy verify_otp — kept for backward compat within service layer.
    # The old /auth/verify-otp endpoint has been removed (clean rename).
    # ---------------------------------------------------------------------------
    async def verify_otp(self, req: VerifyOtpRequest) -> VerifyOtpResponse:
        """DEPRECATED: old phone-based register verification. Use verify_email_otp instead."""
        user = self._db.query(User).filter(User.phone == req.phone).first()
        if not user:
            raise ValueError("USER_NOT_FOUND")

        otp = (
            self._db.query(OtpCode)
            .filter(
                OtpCode.user_id == user.id,
                OtpCode.purpose == OtpPurpose.register,
                OtpCode.used_at.is_(None),
            )
            .order_by(OtpCode.created_at.desc())
            .first()
        )
        if not otp:
            raise ValueError("NO_ACTIVE_OTP")

        if _is_expired(otp.expires_at):
            raise ValueError("OTP_EXPIRED")

        if otp.attempts >= 3:
            raise ValueError("OTP_ATTEMPTS_EXCEEDED")

        if not await verify_pin_async(req.code, otp.code_hash):
            otp.attempts += 1
            self._db.commit()
            raise ValueError("INVALID_OTP")

        otp.used_at = datetime.now(UTC)
        user.kyc_level = KycLevel.tier_1
        user.is_phone_verified = True
        self._db.commit()

        ensure_can_sign_in(user)  # AML Task 5a: no token for a suspended user
        tokens, jti = _issue_token_pair(str(user.id))
        await self._tokens.save(user_id=str(user.id), jti=jti, ttl_seconds=REFRESH_TOKEN_TTL_SECONDS)
        return VerifyOtpResponse(tokens=tokens, pin_set=user.pin_hash is not None)

    async def login(self, req: LoginRequest) -> LoginResponse:
        """B12: phone-only credentials, ``next_action`` routing, inline phone OTP send.

        Replaces the old (email|phone) identifier + always-tokens shape.
        Used by both fresh sign-ups (after register + verify) and the
        existing-user migration path where a tier_1 account predates the
        phone-only-auth contract and still needs to prove ownership of
        the phone before tokens are minted.

        Gate evaluation order: email → phone → pin. The first unverified
        gate decides ``next_action``; the response mirrors what
        /auth/email/verify and /auth/phone/verify already emit so mobile
        can reuse the same router.

        When the phone gate is the first unverified one, we ALSO send a
        fresh phone OTP inline (subject to the cooldown helper) so the
        mobile client can transition straight to the OTP entry screen
        without an extra round-trip. If the cooldown / daily-cap helper
        blocks the send, ``phone_otp_sent=False`` is returned and mobile
        shows the existing-OTP countdown UI instead.
        """
        from app.utils.phone import InvalidPhoneFormat, normalize_to_e164

        try:
            phone = normalize_to_e164(req.phone)
        except InvalidPhoneFormat:
            raise ValueError("INVALID_PHONE_FORMAT")

        user = self._db.query(User).filter(User.phone == phone).first()
        if not user or not await verify_password_async(req.password, user.password_hash):
            raise ValueError("INVALID_CREDENTIALS")
        if not user.is_active:
            raise ValueError("ACCOUNT_DISABLED")
        ensure_can_sign_in(user)

        # Transparent rehash: legacy bcrypt hash → argon2id on next successful
        # login. New users go straight to argon2id at register.
        if password_needs_rehash(user.password_hash):
            user.password_hash = await hash_password_async(req.password)
            self._db.commit()

        response, _jti = await self.login_gates(user)
        return response

    async def login_gates(
        self, user: User, bsid: str | None = None
    ) -> tuple[LoginResponse, str | None]:
        """Email -> phone -> pin gates, then token issue. Shared by password
        login and biometric login. Returns the refresh ``jti`` when tokens
        were issued and saved, else ``None`` (a gate routed elsewhere).
        ``bsid`` is set only by biometric login and stamped on the pair."""
        from app.core.security import create_pin_setup_token

        # Gate evaluation: email → phone → pin.
        if not user.email_verified:
            # Inline email-OTP send — symmetric with the phone gate below.
            # A returning, email-unverified user's login carries no fresh
            # code, and the client no longer holds the email address, so we
            # dispatch one here (subject to the same cooldown / daily-cap
            # helper) and return it alongside ``email`` so mobile can prefill
            # + jump straight to the verify-email screen. A block or send
            # error is reflected via ``email_otp_sent=False`` (mobile then
            # shows the existing-OTP countdown instead of a "we just sent it"
            # toast); login never 500s on the send path.
            email_otp_sent = await self._mint_and_send_email_otp(user)
            return (
                LoginResponse(
                    next_action="email_verification_required",
                    pin_set=user.pin_hash is not None,
                    email=user.email,
                    email_otp_sent=email_otp_sent,
                ),
                None,
            )

        if not user.is_phone_verified:
            # Inline OTP send — shared with verify_email_otp() / the public
            # resend via _mint_and_send_phone_otp. Keyed on the same
            # cooldown / daily-cap helper every other OTP path uses, so a
            # rapid-tap caller can't bypass the resend window by hitting
            # /login repeatedly. A block is reflected via
            # ``phone_otp_sent=False`` — mobile then shows the existing-OTP
            # countdown instead of a "we just sent it" toast.
            phone_otp_sent = await self._mint_and_send_phone_otp(user)
            return (
                LoginResponse(
                    next_action="phone_verification_required",
                    pin_set=user.pin_hash is not None,
                    email=user.email,
                    phone_otp_sent=phone_otp_sent,
                ),
                None,
            )

        if user.pin_hash is None:
            return (
                LoginResponse(
                    next_action="pin_setup_required",
                    pin_set=False,
                    email=user.email,
                    pin_setup_token=create_pin_setup_token(user_id=str(user.id)),
                ),
                None,
            )

        ensure_can_sign_in(user)  # AML Task 5a: no token for a suspended user
        tokens, jti = _issue_token_pair(str(user.id), bsid)
        await self._tokens.save(
            user_id=str(user.id),
            jti=jti,
            ttl_seconds=REFRESH_TOKEN_TTL_SECONDS,
        )
        return (
            LoginResponse(
                next_action="tokens_issued",
                pin_set=True,
                email=user.email,
                tokens=tokens,
            ),
            jti,
        )

    async def refresh(self, refresh_token: str) -> AuthTokens:
        try:
            payload = decode_token(refresh_token)
        except Exception:
            raise ValueError("INVALID_TOKEN")

        if payload.get("typ") != "refresh":
            raise ValueError("INVALID_TOKEN")

        user_id = payload.get("sub")
        if not user_id:
            raise ValueError("INVALID_TOKEN")

        old_jti = payload.get("jti")
        if not old_jti:
            raise ValueError("INVALID_TOKEN")

        # JWT-jti blocklist (Sprint 5c · Task 4.1).
        #
        # The rotation keyspace (RedisTokenStore) catches most revocation
        # scenarios — logout, replay, rotate-out. But the blocklist
        # (TokenRevocationService) is the future-proofing hook: anything
        # that needs to kill a specific jti (a password-change flow that
        # also revokes the active refresh, an admin "kill this token"
        # action) can write the same keyspace the access-token gate
        # already consults. If the refresh endpoint skipped this check,
        # a blocklisted refresh could still mint a new pair. Closing
        # that gap defensively here.
        if self._revocation_svc and await self._revocation_svc.is_revoked(old_jti):
            raise ValueError("INVALID_TOKEN")

        try:
            user_uuid = UUID(user_id)
        except (TypeError, ValueError):
            raise ValueError("INVALID_TOKEN")

        if not await self._tokens.is_valid(user_id=user_id, jti=old_jti):
            # Reuse interval: a token rotated out moments ago is answered
            # with the pair that rotation produced (idempotent retry). The
            # user + tokens_revoked_at gates still apply, and revoke_all
            # clears the grace entries, so "log out everywhere" wins.
            grace = await load_grace_pair(
                self._tokens, user_id=user_id, old_jti=old_jti, decode=decode_token,
            )
            if grace is not None:
                self._load_user_or_raise(user_uuid, payload)
                return AuthTokens(**grace)
            # Replay attack or revoked token — nuke all sessions for this user
            log.warning(
                "Refresh token replay detected — revoking all sessions for user_id=%s jti=%s",
                user_id,
                old_jti,
            )
            # A token minted before the user's last log-out-everywhere (password
            # reset, PIN change) is just dead, not evidence of theft: refuse it
            # without stamping again, or the session opened after the reset
            # would be killed by this stale one.
            owner = self._db.query(User).filter(User.id == user_uuid).first()
            if owner is not None and token_issued_at_or_before(
                payload, owner.tokens_revoked_at
            ):
                raise ValueError("INVALID_TOKEN")
            try:
                # Stamp first: the access tokens of every session die with the
                # refresh tokens, not at their own expiry.
                stamp_tokens_revoked(self._db, user_uuid)
                delete_biometric_key(self._db, user_uuid)
                self._db.commit()
            finally:
                # Clear the refresh keyspace even if the DB step failed.
                await self._tokens.revoke_all(user_id=user_id)
            raise ValueError("INVALID_TOKEN")

        user = self._load_user_or_raise(user_uuid, payload)
        revoked_before = user.tokens_revoked_at

        ensure_can_sign_in(user)  # AML Task 5a: no token for a suspended user
        new_tokens, new_jti = _issue_token_pair(str(user.id), bsid_from_claims(payload))
        # Save the new pair BEFORE revoking the old jti (see commit_rotation):
        # a failure here must not burn the caller's only valid token.
        pair = await commit_rotation(
            self._tokens,
            user_id=str(user.id),
            old_jti=old_jti,
            new_jti=new_jti,
            pair=new_tokens.model_dump(),
            refresh_ttl_seconds=REFRESH_TOKEN_TTL_SECONDS,
            grace_seconds=settings.REFRESH_REUSE_GRACE_SECONDS,
        )
        # A revoke that committed while we were validating and saving must win.
        if await revoked_since_rotation(
            self._db, user, revoked_before, self._tokens, new_jti=new_jti
        ):
            raise ValueError("INVALID_TOKEN")
        return AuthTokens(**pair)

    def _load_user_or_raise(self, user_uuid: UUID, payload: dict) -> User:
        user = self._db.query(User).filter(User.id == user_uuid).first()
        if not user:
            raise ValueError("USER_NOT_FOUND")

        # Task 4.2: enforce "log me out everywhere" on refresh too.
        # ``get_current_user`` checks this for access tokens; we mirror
        # it here so an old refresh issued before a password change
        # can't be exchanged for a fresh access pair.
        # Shared millisecond-precision compare; see ``token_issued_at_or_before``.
        if token_issued_at_or_before(payload, user.tokens_revoked_at):
            raise ValueError("INVALID_TOKEN")
        return user

    async def set_pin(self, user_id: UUID, pin: str) -> None:
        user = self._db.query(User).filter(User.id == user_id).first()
        if not user:
            raise ValueError("USER_NOT_FOUND")
        user.pin_hash = await hash_pin_async(pin)
        delete_biometric_key(self._db, user.id)
        self._db.commit()

    async def set_pin_first_time(
        self,
        *,
        scoped_token: str,
        pin: str,
        revocation_svc: "TokenRevocationService",
    ) -> "SetPinFirstTimeResponse":
        """Consume a scoped pin_setup token, set the PIN, issue full tokens.

        One-time use: the scoped token's jti is added to the
        TokenRevocationService blocklist on success so the same token
        cannot be replayed.

        Defense-in-depth: even when the token is valid, we re-check
        both verification gates (email + phone) before accepting the
        PIN. A token minted before a state mutation (admin clearing
        a verification flag, race conditions) must not bypass them.
        """
        from app.core.security import (
            InvalidPinSetupToken,
            verify_pin_setup_token,
        )
        from app.schemas.auth import SetPinFirstTimeResponse

        try:
            claims = verify_pin_setup_token(scoped_token)
        except InvalidPinSetupToken:
            raise ValueError("INVALID_PIN_SETUP_TOKEN")

        jti = claims.get("jti")
        if not jti:
            raise ValueError("INVALID_PIN_SETUP_TOKEN")
        if await revocation_svc.is_revoked(jti):
            raise ValueError("INVALID_PIN_SETUP_TOKEN")

        try:
            user_uuid = UUID(claims["sub"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("INVALID_PIN_SETUP_TOKEN")
        user = self._db.query(User).filter(User.id == user_uuid).first()
        if not user:
            raise ValueError("USER_NOT_FOUND")
        if not (user.email_verified and user.is_phone_verified):
            raise ValueError("GATES_NOT_MET")
        if user.pin_hash is not None:
            raise ValueError("PIN_ALREADY_SET")
        ensure_can_sign_in(user)  # AML Task 5a: refuse before writing anything

        user.pin_hash = await hash_pin_async(pin)
        delete_biometric_key(self._db, user.id)
        self._db.commit()

        # One-time use: blocklist the jti for the remainder of its TTL.
        exp = int(claims.get("exp", 0))
        await revocation_svc.revoke(jti=jti, exp_unix_seconds=exp)

        ensure_can_sign_in(user)  # AML Task 5a: no token for a suspended user
        tokens, refresh_jti = _issue_token_pair(str(user.id))
        await self._tokens.save(
            user_id=str(user.id),
            jti=refresh_jti,
            ttl_seconds=REFRESH_TOKEN_TTL_SECONDS,
        )
        return SetPinFirstTimeResponse(pin_set=True, tokens=tokens)

    # ── Phone change (Sprint 5c · Task 5.1) ──────────────────────────────
    #
    # Two-step, OTP-on-the-NEW-phone flow:
    #
    #   1) request_phone_change → mint a fresh request_id + OTP, stash
    #      the (user_id, new_phone, otp) triple in Redis under
    #      ``phone_change:{request_id}`` with a 10-minute TTL, and SMS
    #      the OTP to the *new* phone via Termii (same client as the
    #      Tier 1 phone verification flow).
    #   2) confirm_phone_change → look up the triple, enforce that the
    #      authenticated user matches the one bound to the request, then
    #      rewrite ``users.phone`` + ``is_phone_verified=True`` and revoke
    #      every session (access via ``tokens_revoked_at`` stamp, refresh
    #      via ``RedisTokenStore.revoke_all``).
    #
    # Why Redis instead of the OtpCode table that the Tier 1 flow uses:
    # the OtpCode rows are keyed on (user_id, purpose=phone_verification)
    # and would collide with the Tier 1 verification flow if we reused
    # that purpose. The new-phone value also needs to be carried alongside
    # the OTP across the two calls — OtpCode has a ``phone`` column but
    # also has the existing semantics tied to it. A separate Redis bucket
    # with a short TTL is cleaner and is the same pattern PIN tokens use.

    PHONE_CHANGE_TTL_SECONDS = 600  # 10 minutes — matches mobile UX cap.
    _PHONE_CHANGE_KEY_PREFIX = "phone_change:"

    def _phone_change_key(self, request_id: str) -> str:
        return f"{self._PHONE_CHANGE_KEY_PREFIX}{request_id}"

    async def request_phone_change(self, user_id: UUID, new_phone: str) -> str:
        """Mint a phone-change request and SMS an OTP to ``new_phone``.

        Returns the opaque ``request_id`` the caller must echo back to
        ``confirm_phone_change``.

        Raises:
          USER_NOT_FOUND      — defensive; auth gate should make this impossible.
          PHONE_ALREADY_IN_USE — another active user row already owns this phone.
        """
        if self._redis is None:
            # Defensive — production wiring always injects redis. If a
            # test constructs AuthService without it and exercises this
            # path, surface the omission immediately rather than at the
            # cryptic ``await None.setex(...)`` line below.
            raise RuntimeError("AuthService requires a redis client for phone change")

        user = self._db.query(User).filter(User.id == user_id).first()
        if not user:
            raise ValueError("USER_NOT_FOUND")

        # Uniqueness guard. The DB-level unique index would also catch
        # this at confirm time, but we want to fail loud here so the
        # user does not waste an SMS cost / OTP attempt on a phone they
        # cannot ever land on.
        collision = (
            self._db.query(User)
            .filter(User.phone == new_phone, User.id != user_id)
            .first()
        )
        if collision is not None:
            raise ValueError("PHONE_ALREADY_IN_USE")

        request_id = _uuid_mod.uuid4().hex
        otp = f"{secrets.randbelow(1_000_000):06d}"
        # Encode the triple as a pipe-separated payload — keys/values
        # never contain a pipe (UUID hex, E.164 NG phone, 6-digit OTP),
        # so split is unambiguous. Cheaper than JSON for a 3-field value.
        payload = f"{user_id}|{new_phone}|{otp}"
        await self._redis.setex(
            self._phone_change_key(request_id),
            self.PHONE_CHANGE_TTL_SECONDS,
            payload,
        )

        # Send via Termii (sync wrapper around the async client method —
        # mirrors send_phone_otp above).
        await self._send_otp_sms(phone=new_phone, code=otp, user_id=user.id)
        return request_id

    async def confirm_phone_change(
        self, user_id: UUID, request_id: str, otp: str
    ) -> None:
        """Apply a previously-requested phone change.

        Verifies the OTP and the user-binding, then rewrites
        ``users.phone`` + ``is_phone_verified``, stamps
        ``tokens_revoked_at`` (so every outstanding access token gets
        rejected at the gate), and nukes the refresh-token keyspace for
        this user via ``RedisTokenStore.revoke_all``.

        Raises:
          INVALID_REQUEST — request_id unknown or expired.
          USER_MISMATCH   — request_id was minted for a different user.
          INVALID_OTP     — OTP did not match the stored value.
          USER_NOT_FOUND  — defensive; auth gate should make this impossible.
          PHONE_ALREADY_IN_USE — race: another user grabbed the phone
                                 between request and confirm.
        """
        if self._redis is None:
            raise RuntimeError("AuthService requires a redis client for phone change")

        raw = await self._redis.get(self._phone_change_key(request_id))
        if raw is None:
            raise ValueError("INVALID_REQUEST")
        # FakeRedis with decode_responses=True returns str; real Redis with
        # decode_responses=True does the same. Be defensive about both.
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        try:
            stored_user_id, new_phone, expected_otp = raw.split("|", 2)
        except ValueError as exc:  # pragma: no cover — corrupted payload
            raise ValueError("INVALID_REQUEST") from exc

        if stored_user_id != str(user_id):
            raise ValueError("USER_MISMATCH")
        # Constant-time compare so response timing can't leak how many
        # leading digits matched. Bytes, because compare_digest rejects
        # non-ASCII str (the schema restricts to digits; the service is
        # also called directly).
        if not hmac.compare_digest(otp.encode(), expected_otp.encode()):
            raise ValueError("INVALID_OTP")

        user = self._db.query(User).filter(User.id == user_id).first()
        if not user:
            raise ValueError("USER_NOT_FOUND")

        # Re-check uniqueness at apply time. Between request and confirm
        # another user could in principle grab the phone (signup race);
        # don't trample their row — let the unique index catch it but
        # surface the friendly code.
        collision = (
            self._db.query(User)
            .filter(User.phone == new_phone, User.id != user_id)
            .first()
        )
        if collision is not None:
            raise ValueError("PHONE_ALREADY_IN_USE")

        user.phone = new_phone
        user.is_phone_verified = True
        user.tokens_revoked_at = datetime.now(UTC)
        delete_biometric_key(self._db, user.id)
        self._db.commit()

        # Drop every outstanding refresh token. The access-token side is
        # covered by ``tokens_revoked_at`` — same pattern as
        # /auth/password/change.
        await self._tokens.revoke_all(user_id=str(user.id))

        # One-shot: a successful confirm consumes the request. Replay
        # protection — a leaked request_id+OTP pair cannot be reused.
        await self._redis.delete(self._phone_change_key(request_id))

    async def forgot_password(self, identifier: str) -> None:
        from app.utils.phone import InvalidPhoneFormat, normalize_to_e164
        # Emails are stored lowercased; canonicalise the email arm so a reset
        # with "Example@X.com" matches the stored "example@x.com". A phone
        # arm keeps its exact form for E.164 normalisation below.
        email = normalize_email(identifier) if "@" in identifier else identifier
        try:
            # Phones are stored E.164; normalise a local/intl number so a
            # reset with "09066128757" matches the stored "+2349066128757".
            phone = normalize_to_e164(identifier)
        except InvalidPhoneFormat:
            phone = identifier  # an email — matched on the email column
        user = (
            self._db.query(User)
            .filter((User.email == email) | (User.phone == phone))
            .first()
        )
        if not user or user.deleted_at is not None:
            # Silent — do not reveal whether account exists. An account in the
            # deletion grace window is treated as gone: a reset code would be
            # a way back into a profile the owner asked us to delete.
            return

        # Channels (spec 2026-10-13-password-reset-email-delivery-design.md):
        # an SMS can be rejected carrier-side while Termii still reports
        # success, so a verified email is a second, independent route. An
        # email identifier gets email only; an email the owner never verified
        # never receives a reset code (a typo'd address would be a takeover),
        # so that case falls back to SMS.
        email_ok = bool(user.email_verified)
        # A phone number nobody proved they own (anyone can type one at
        # sign-up) never receives a reset code: it would hand the account to
        # whoever holds that number.
        phone_ok = bool(user.is_phone_verified)
        send_email = email_ok
        send_sms = phone_ok and ("@" not in identifier or not email_ok)
        if not (send_email or send_sms):
            return  # no verified route: silent, like the not-found arm

        try:
            _check_otp_cooldown(
                self._db, user_id=user.id, purpose=OtpPurpose.password_reset,
            )
        except (OtpCooldownActive, OtpDailyCapExceeded):
            # Silent like the not-found arm; the previous code stays valid.
            return

        code = f"{secrets.randbelow(1_000_000):06d}"
        otp = OtpCode(
            user_id=user.id,
            phone=user.phone,
            code_hash=await hash_pin_async(code),
            purpose=OtpPurpose.password_reset,
            expires_at=datetime.now(UTC) + timedelta(minutes=settings.OTP_EXPIRE_MINUTES),
        )
        self._db.add(otp)
        self._db.commit()

        # Channels are isolated: one failing must not stop the other. Only
        # when nothing went out does the caller see an error.
        delivered = False
        last_exc: Exception | None = None
        if send_email:
            try:
                await self._send_password_reset_email(
                    to=user.email, code=code, user_id=user.id,  # type: ignore[arg-type]
                )
                delivered = True
            except Exception as exc:  # noqa: BLE001
                log.warning("auth: password reset email failed user=%s err=%s", user.id, exc)
                last_exc = exc
                send_sms = phone_ok  # email was the only route: fall back to SMS
        if send_sms:
            try:
                await self._send_otp_sms(phone=user.phone, code=code, user_id=user.id)
                delivered = True
            except Exception as exc:  # noqa: BLE001
                log.warning("auth: password reset sms failed user=%s err=%s", user.id, exc)
                last_exc = exc
        if not delivered and last_exc is not None:
            # Nothing reached the user: drop the code so it neither starts the
            # resend cooldown nor counts toward the daily cap on a retry.
            self._db.delete(otp)
            self._db.commit()
            raise last_exc

    async def reset_password(self, identifier: str, code: str, new_password: str) -> None:
        from app.utils.phone import InvalidPhoneFormat, normalize_to_e164
        email = normalize_email(identifier) if "@" in identifier else identifier
        try:
            phone = normalize_to_e164(identifier)
        except InvalidPhoneFormat:
            phone = identifier  # an email — matched on the email column
        user = (
            self._db.query(User)
            .filter((User.email == email) | (User.phone == phone))
            .first()
        )
        if not user or user.deleted_at is not None:
            raise ValueError("USER_NOT_FOUND")

        otp = (
            self._db.query(OtpCode)
            .filter(
                OtpCode.user_id == user.id,
                OtpCode.purpose == OtpPurpose.password_reset,
                OtpCode.used_at.is_(None),
            )
            .order_by(OtpCode.created_at.desc())
            .first()
        )
        if not otp:
            raise ValueError("NO_ACTIVE_OTP")

        if _is_expired(otp.expires_at):
            raise ValueError("OTP_EXPIRED")

        if otp.attempts >= 3:
            raise ValueError("OTP_ATTEMPTS_EXCEEDED")

        if not await verify_pin_async(code, otp.code_hash):
            otp.attempts += 1
            self._db.commit()
            raise ValueError("INVALID_OTP")

        otp.used_at = datetime.now(UTC)
        user.password_hash = await hash_password_async(new_password)
        # Same mechanism as /password/change: the stamp kills outstanding
        # access tokens (7-day TTL), revoke_all kills refresh + grace keys.
        user.tokens_revoked_at = datetime.now(UTC)  # type: ignore[assignment]
        delete_biometric_key(self._db, user.id)
        self._db.commit()

        await self._tokens.revoke_all(user_id=str(user.id))
