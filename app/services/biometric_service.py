"""Biometric unlock + payment authority (spec §3.2-3.4).

Security contract: a challenge nonce is consumed (atomic GETDEL) *before* any
signature check, on every path, so a failed signature still burns it. That
GETDEL is the only replay protection. Bad signatures never touch the PIN
attempt counter; PIN lockout blocks every biometric path.
"""

import base64
import hashlib
import json
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from cryptography.hazmat.primitives import serialization
from jwt import PyJWTError
from loguru import logger
from redis.asyncio import Redis
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app.core.config import settings
from app.core.redis_keys import (
    bio_pay_block_unbound_key,
    bio_pay_ok_key,
    bsid_from_claims,
)
from app.core.security import InvalidBioNotMeToken, decode_token, verify_bio_not_me_token
from app.db.models.biometric_key import BiometricKey
from app.db.models.customer_security import SecurityEvent
from app.db.models.user import User
from app.services.biometric_crypto import (
    InvalidBiometricSignature,
    InvalidPublicKey,
    build_message,
    build_message_v2,
    load_public_key,
    verify_signature,
)
from app.services.biometric_revocation import delete_biometric_key
from app.services.pin_service import (
    AccountDisabled,
    InvalidPinLoginToken,
    PinLocked,
    PinService,
)
from app.services.token_store import TokenStore
from app.services.user_access_errors import ensure_can_sign_in

if TYPE_CHECKING:
    from app.schemas.auth import LoginResponse
    from app.services.auth_service import AuthService

__all__ = [
    "AccountDisabled",
    "BiometricLoginDisabled",
    "BiometricNotEnrolled",
    "BiometricPaused",
    "BiometricService",
    "ChallengeExpired",
    "InvalidBioNotMeToken",
    "InvalidBiometricSignature",
    "InvalidPublicKey",
    "PinLocked",
    "PinRequired",
]

Purpose = Literal["enroll", "unlock", "pay"]
CHALLENGE_TTL_SECONDS = 60
LOGIN_FAIL_LIMIT = 5
LOGIN_FAIL_WINDOW_SECONDS = 1800
LOGIN_PAUSE_SECONDS = 1800
BIO_PAY_BLOCK_TTL_SECONDS = 30 * 86400
NOT_ME_USED_TTL_SECONDS = 7 * 86400


class ChallengeExpired(Exception):
    pass


class BiometricNotEnrolled(Exception):
    pass


class BiometricPaused(Exception):
    """Key paused after repeated bad login signatures."""


class BiometricLoginDisabled(Exception):
    """Login kill switch is off (raised by the route, not the service)."""


class PinRequired(Exception):
    """First money op after a biometric sign in must use the PIN (L4b)."""


def _hash8(value: object) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()[:8]


def _aware(ts: datetime | None) -> datetime | None:
    if ts is not None and ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts


def _canonical_public_key_b64(public_key_b64: str) -> str:
    key = load_public_key(public_key_b64)
    der = key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return base64.b64encode(der).decode()


class BiometricService:
    def __init__(self, *, db: Session, redis: Redis, pin_service: PinService) -> None:
        self._db = db
        self._redis = redis
        self._pin = pin_service

    @staticmethod
    def _chal_key(nonce: str) -> str:
        return f"bio_chal:{nonce}"

    @staticmethod
    def _log(
        event: str,
        user_id: object,
        device_id: str | None,
        outcome: str,
        key_id: object = None,
    ) -> None:
        # key_id and device_id are only ever logged as short hashes.
        logger.info(
            "biometric",
            event=event,
            user_id=str(user_id),
            device_hash=_hash8(device_id) if device_id is not None else None,
            key_hash=_hash8(key_id) if key_id is not None else None,
            outcome=outcome,
        )

    async def create_challenge(self, *, user_id: UUID, device_id: str, purpose: Purpose) -> str:
        nonce = secrets.token_urlsafe(32)
        payload = json.dumps({"purpose": purpose, "user_id": str(user_id), "device_id": device_id})
        await self._redis.set(self._chal_key(nonce), payload, ex=CHALLENGE_TTL_SECONDS, nx=True)
        return nonce

    async def user_id_for_unlock_challenge(self, *, refresh_token: str) -> UUID:
        """Decode + typ check only (no replay/revocation checks): the unlock
        call itself performs the full gate before any token is issued."""
        try:
            payload = decode_token(refresh_token)
        except PyJWTError:
            raise InvalidPinLoginToken()
        if payload.get("typ") != "refresh":
            raise InvalidPinLoginToken()
        try:
            return UUID(str(payload.get("sub")))
        except (TypeError, ValueError):
            raise InvalidPinLoginToken()

    async def _consume(
        self, *, nonce: str, purpose: Purpose, user_id: UUID, device_id: str
    ) -> dict:
        raw = await self._redis.getdel(self._chal_key(nonce))
        if raw is None:
            raise ChallengeExpired()
        try:
            stored = json.loads(raw)
        except (TypeError, ValueError):
            raise ChallengeExpired()
        if (
            not isinstance(stored, dict)
            or stored.get("purpose") != purpose
            or stored.get("user_id") != str(user_id)
            or stored.get("device_id") != device_id
        ):
            raise ChallengeExpired()
        return stored

    @staticmethod
    def _message(stored: dict, nonce: str) -> bytes:
        return build_message(
            purpose=stored["purpose"],
            nonce=nonce,
            user_id=stored["user_id"],
            device_id=stored["device_id"],
        )

    def get_key(self, *, user_id: UUID) -> BiometricKey | None:
        return self._db.query(BiometricKey).filter(BiometricKey.user_id == user_id).first()

    async def enroll(
        self,
        *,
        user: User,
        device_id: str,
        public_key_b64: str,
        platform: str,
        pin: str,
        nonce: str,
        signature_b64: str,
        bsid: str | None = None,
    ) -> BiometricKey:
        # The PIN typed here is a PIN check in the caller's own session, so it
        # also lifts that session's first-payment block (and only that one).
        await self._pin.verify_async(user_id=user.id, pin=pin, bsid=bsid)
        canonical = _canonical_public_key_b64(public_key_b64)  # InvalidPublicKey
        try:
            stored = await self._consume(
                nonce=nonce, purpose="enroll", user_id=user.id, device_id=device_id
            )
        except ChallengeExpired:
            self._log("enroll", user.id, device_id, "challenge_expired")
            raise
        try:
            verify_signature(
                public_key_b64=public_key_b64,
                message=self._message(stored, nonce),
                signature_b64=signature_b64,
            )
        except InvalidBiometricSignature:
            self._log("enroll", user.id, device_id, "bad_signature")
            raise

        row = self.get_key(user_id=user.id)
        if row is None:
            row = BiometricKey(
                user_id=user.id,
                device_id=device_id,
                public_key=canonical,
                platform=platform,
                key_id=uuid.uuid4(),
                enrolled_at=datetime.now(UTC),
            )
            self._db.add(row)
        else:
            row.device_id = device_id
            row.public_key = canonical
            row.platform = platform
            row.last_used_at = None
            row.last_login_at = None
            row.key_id = uuid.uuid4()
            row.enrolled_at = datetime.now(UTC)
        self._db.commit()
        self._db.refresh(row)
        self._log("enroll", user.id, device_id, "success")
        return row

    async def _verify_with_key(
        self,
        *,
        event: str,
        purpose: Purpose,
        user: User,
        device_id: str,
        nonce: str,
        signature_b64: str,
        check_pay_block: bool = False,
        bsid: str | None = None,
    ) -> None:
        if await self._pin.is_locked(user.id):
            self._log(event, user.id, device_id, "pin_locked")
            raise PinLocked()
        if check_pay_block and (
            not await self._redis.exists(bio_pay_ok_key(user.id, bsid))
            if bsid
            else await self._redis.exists(bio_pay_block_unbound_key(user.id))
        ):
            self._log(event, user.id, device_id, "pin_required")
            raise PinRequired()
        row = self.get_key(user_id=user.id)
        if row is None or row.device_id != device_id:
            self._log(event, user.id, device_id, "not_enrolled")
            raise BiometricNotEnrolled()
        try:
            stored = await self._consume(
                nonce=nonce, purpose=purpose, user_id=user.id, device_id=device_id
            )
        except ChallengeExpired:
            self._log(event, user.id, device_id, "challenge_expired")
            raise
        try:
            verify_signature(
                public_key_b64=row.public_key,
                message=self._message(stored, nonce),
                signature_b64=signature_b64,
            )
        except InvalidBiometricSignature:
            self._log(event, user.id, device_id, "bad_signature")
            raise
        try:
            row.last_used_at = datetime.now(UTC)
            self._db.commit()
        except StaleDataError:
            # Key revoked/replaced concurrently: fail closed. Any other DB
            # error is an outage, not a revoke: it propagates as a 5xx.
            self._db.rollback()
            self._log(event, user.id, device_id, "not_enrolled")
            raise BiometricNotEnrolled()
        self._log(event, user.id, device_id, "success")

    async def unlock(
        self,
        *,
        refresh_token: str,
        device_id: str,
        nonce: str,
        signature_b64: str,
        token_store: TokenStore,
    ) -> tuple[str, str, UUID]:
        payload, uid, jti, grace = await self._pin.verify_refresh_for_login(
            refresh_token=refresh_token, token_store=token_store
        )
        user = self._pin.load_active_user(uid)
        self._pin.check_not_revoked(user, payload)
        revoked_before = user.tokens_revoked_at
        await self._verify_with_key(
            event="unlock",
            purpose="unlock",
            user=user,
            device_id=device_id,
            nonce=nonce,
            signature_b64=signature_b64,
        )
        row = self.get_key(user_id=user.id)
        if row is None:  # revoked between verify and read: fail closed
            raise BiometricNotEnrolled()
        key_id = row.key_id
        access, refresh = await self._pin.rotate_after_login(
            token_store=token_store,
            user_id_str=uid,
            old_jti=jti,
            grace_pair=grace,
            user=user,
            revoked_before=revoked_before,
            bsid=bsid_from_claims(payload),
        )
        return access, refresh, key_id

    def status_for_device(self, *, user_id: UUID, device_id: str) -> UUID | None:
        """key_id when this device holds the user's biometric row, else None."""
        row = self.get_key(user_id=user_id)
        if row is None or row.device_id != device_id:
            return None
        return row.key_id

    async def verify_for_payment(
        self,
        *,
        user: User,
        device_id: str,
        nonce: str,
        signature_b64: str,
        bsid: str | None = None,
    ) -> str:
        """``bsid`` is the bearer token's biometric session id: only that
        session's first-payment block applies (none when absent)."""
        await self._verify_with_key(
            event="pay",
            purpose="pay",
            user=user,
            device_id=device_id,
            nonce=nonce,
            signature_b64=signature_b64,
            check_pay_block=True,
            bsid=bsid,
        )
        return self._pin.mint_pin_token(user.id)

    def revoke(self, *, user_id: UUID) -> None:
        if self._db.query(BiometricKey.user_id).filter(BiometricKey.user_id == user_id).first():
            # The customer turned face login off (AML rule R15).
            self._db.add(
                SecurityEvent(
                    user_id=user_id,
                    kind="protection_changed",
                    detail={"applied": {"face_login": False}},
                )
            )
        delete_biometric_key(self._db, user_id)
        self._db.commit()
        self._log("revoke", user_id, None, "success")

    # ------------------------------------------------------------------
    # Passwordless login (spec 6.3). The signed message is built from the
    # STORED challenge only; the nonce is burned (GETDEL) before any check.
    # ------------------------------------------------------------------

    @staticmethod
    def _fail_key(key_id) -> str:
        return f"bio_login_fail:{key_id}"

    @staticmethod
    def _paused_key(key_id) -> str:
        return f"bio_login_paused:{key_id}"

    def resolve_login_key(self, *, key_id: UUID, device_id: str) -> BiometricKey | None:
        row = self._db.query(BiometricKey).filter(BiometricKey.key_id == key_id).first()
        if row is None or row.device_id != device_id:
            return None
        return row

    def _is_inactive(self, row: BiometricKey) -> bool:
        stamps = [
            t
            for t in (_aware(row.enrolled_at), _aware(row.last_used_at), _aware(row.last_login_at))
            if t is not None
        ]
        if not stamps:
            return True  # no activity record at all: fail closed
        cutoff = datetime.now(UTC) - timedelta(days=settings.BIOMETRIC_LOGIN_INACTIVITY_DAYS)
        return max(stamps) < cutoff

    def _expire_row(self, row: BiometricKey) -> None:
        # Only the expired row: a concurrent re-enroll may have replaced it.
        self._db.query(BiometricKey).filter(
            BiometricKey.id == row.id, BiometricKey.key_id == row.key_id
        ).delete(synchronize_session=False)
        self._db.commit()

    def _load_login_user(self, row: BiometricKey) -> User:
        user = self._db.query(User).filter(User.id == row.user_id).first()
        if user is None or user.is_active is False or user.deleted_at is not None:
            raise AccountDisabled()
        ensure_can_sign_in(user)  # AML Task 5a: 403 ACCOUNT_SUSPENDED
        return user

    def get_login_user(self, row: BiometricKey) -> User:
        """The owner of ``row`` (for the post-login alert)."""
        return self._load_login_user(row)

    async def create_login_challenge(self, *, key_id: UUID, device_id: str) -> str:
        row = self.resolve_login_key(key_id=key_id, device_id=device_id)
        if row is None:
            self._log("login_challenge", "-", device_id, "not_enrolled", key_id)
            raise BiometricNotEnrolled()
        if self._is_inactive(row):
            user_id = row.user_id
            self._expire_row(row)
            self._log("login_challenge", user_id, device_id, "inactive", key_id)
            raise BiometricNotEnrolled()
        user = self._load_login_user(row)
        if await self._pin.is_locked(user.id):
            self._log("login_challenge", user.id, device_id, "pin_locked", key_id)
            raise PinLocked()
        if await self._redis.exists(self._paused_key(row.key_id)):
            self._log("login_challenge", user.id, device_id, "paused", key_id)
            raise BiometricPaused()
        nonce = secrets.token_urlsafe(32)
        payload = json.dumps(
            {
                "v": 2,
                "purpose": "login",
                "key_id": str(row.key_id),
                "device_id": row.device_id,
                "user_id": str(user.id),
            }
        )
        await self._redis.set(self._chal_key(nonce), payload, ex=CHALLENGE_TTL_SECONDS, nx=True)
        return nonce

    async def _register_failed_login(self, *, key_id: UUID, user_id: UUID) -> None:
        # SET NX EX then INCR: the TTL exists from the first failure, so a
        # crash between the two calls can never leave a counter with no expiry.
        await self._redis.set(self._fail_key(key_id), 0, nx=True, ex=LOGIN_FAIL_WINDOW_SECONDS)
        fails = await self._redis.incr(self._fail_key(key_id))
        if fails >= LOGIN_FAIL_LIMIT:
            await self._redis.set(self._paused_key(key_id), "1", ex=LOGIN_PAUSE_SECONDS)
            await self._redis.delete(self._fail_key(key_id))
            logger.warning(
                "biometric login key paused after repeated bad signatures",
                alert="biometric_login_paused",
                key_hash=_hash8(key_id),
                user_hash=_hash8(user_id),
            )

    async def login(
        self,
        *,
        key_id: UUID,
        device_id: str,
        nonce: str,
        signature_b64: str,
        auth_service: "AuthService",
        token_store: TokenStore,
    ) -> tuple["LoginResponse", BiometricKey | None]:
        # 2. Burn the challenge first, on every path.
        raw = await self._redis.getdel(self._chal_key(nonce))
        if raw is None:
            raise ChallengeExpired()
        try:
            stored = json.loads(raw)
        except (TypeError, ValueError):
            raise ChallengeExpired()
        if (
            not isinstance(stored, dict)
            or stored.get("v") != 2
            or stored.get("purpose") != "login"
            or stored.get("key_id") != str(key_id)
            or stored.get("device_id") != device_id
        ):
            raise ChallengeExpired()

        # 3. Reload the key row (it may have been replaced since the challenge).
        row = self.resolve_login_key(key_id=key_id, device_id=device_id)
        if row is None:
            self._log("login", "-", device_id, "not_enrolled", key_id)
            raise BiometricNotEnrolled()
        # 4. Inactivity, pause.
        if self._is_inactive(row):
            user_id = row.user_id
            self._expire_row(row)
            self._log("login", user_id, device_id, "inactive", key_id)
            raise BiometricNotEnrolled()
        if await self._redis.exists(self._paused_key(row.key_id)):
            self._log("login", row.user_id, device_id, "paused", key_id)
            raise BiometricPaused()
        # 5. User gates that do not route through next_action.
        user = self._load_login_user(row)
        if await self._pin.is_locked(user.id):
            self._log("login", user.id, device_id, "pin_locked", key_id)
            raise PinLocked()
        revoked_at = _aware(user.tokens_revoked_at)
        if revoked_at is not None and _aware(row.enrolled_at) <= revoked_at:
            self._expire_row(row)  # L10: key predates a "sign out everywhere"
            self._log("login", user.id, device_id, "stale_key", key_id)
            raise BiometricNotEnrolled()

        # 6. Signature over the message rebuilt from the stored challenge.
        try:
            verify_signature(
                public_key_b64=row.public_key,
                message=build_message_v2(
                    nonce=nonce, key_id=stored["key_id"], device_id=stored["device_id"]
                ),
                signature_b64=signature_b64,
            )
        except InvalidBiometricSignature:
            await self._register_failed_login(key_id=row.key_id, user_id=user.id)
            self._log("login", user.id, device_id, "bad_signature", key_id)
            raise

        # Signature verified: mint a fresh bsid for the issued pair. The session is
        # blocked from paying until a PIN is typed in it (no key to set: a bsid
        # without a bio_pay_ok marker is blocked).
        user_id = user.id
        bsid = secrets.token_hex(16)

        # 7. Same gates + token issue as /auth/login.
        row_pk, row_key_id, row_public_key = row.id, row.key_id, row.public_key
        revoked_before = _aware(user.tokens_revoked_at)
        response, jti = await auth_service.login_gates(user, bsid)
        if jti is None:  # gate routed elsewhere: nothing was issued
            # No tokens carry this bsid. The follow-on OTP / pin-setup session
            # has none either, yet the device key still exists: use the
            # unbound per-user block so its first biometric pay needs the PIN.
            await self._redis.set(
                bio_pay_block_unbound_key(user_id), "1", ex=BIO_PAY_BLOCK_TTL_SECONDS
            )
            self._log("login", user_id, device_id, "gate_routed", key_id)
            return response, None

        async def _abort(outcome: str) -> None:
            await token_store.revoke(user_id=str(user_id), jti=jti)
            self._log("login", user_id, device_id, outcome, key_id)
            raise BiometricNotEnrolled()

        now = datetime.now(UTC)
        updated = (
            self._db.query(BiometricKey)
            .filter(
                BiometricKey.id == row_pk,
                BiometricKey.key_id == row_key_id,
                BiometricKey.public_key == row_public_key,
            )
            .update({"last_login_at": now, "last_used_at": now}, synchronize_session=False)
        )
        if updated == 0:
            self._db.rollback()
            await _abort("key_replaced")
        self._db.commit()

        # L10 post-save re-check: did a revoke land while we were saving?
        self._db.refresh(user)
        if _aware(user.tokens_revoked_at) != revoked_before:
            await _abort("revoked_mid_login")

        fresh = self.resolve_login_key(key_id=key_id, device_id=device_id)
        if fresh is None:  # deleted between commit and now: fail closed
            await _abort("key_deleted")
        await self._redis.delete(self._fail_key(row_key_id))
        self._log("login", user_id, device_id, "success", key_id)
        return response, fresh

    # ------------------------------------------------------------------
    # "This was not me" (spec 6.7). A kill path: no flag checks, no bearer.
    # ------------------------------------------------------------------

    async def not_me(self, *, token: str, token_store: TokenStore) -> None:
        """Consume a bio-not-me token: delete the user's biometric key and
        sign them out everywhere. Raises InvalidBioNotMeToken for a bad,
        expired, wrong-scope or already used token. A token for a user that
        no longer exists succeeds without side effects (reveals nothing)."""
        claims = verify_bio_not_me_token(token)
        jti = claims["jti"]
        # Atomic single use, claimed before any side effect.
        claimed = await self._redis.set(
            f"bio_not_me_used:{jti}", "1", nx=True, ex=NOT_ME_USED_TTL_SECONDS
        )
        if not claimed:
            raise InvalidBioNotMeToken("already used")
        try:
            user_id = UUID(str(claims["sub"]))
        except ValueError:
            return
        try:
            user = self._db.query(User).filter(User.id == user_id).first()
            if user is None:
                return
            delete_biometric_key(self._db, user_id)
            user.tokens_revoked_at = datetime.now(UTC)
            self._db.commit()
        except Exception:
            # Nothing was revoked: release the single-use claim so the owner
            # can press the link again instead of getting a false 410.
            self._db.rollback()
            await self._redis.delete(f"bio_not_me_used:{jti}")
            raise
        await token_store.revoke_all(user_id=str(user_id))
        self._log("not_me", user_id, None, "success")
