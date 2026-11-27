"""Biometric unlock + payment authority (spec §3.2-3.4).

Security contract: a challenge nonce is consumed (atomic GETDEL) *before* any
signature check, on every path, so a failed signature still burns it. That
GETDEL is the only replay protection. Bad signatures never touch the PIN
attempt counter; PIN lockout blocks every biometric path.
"""
import base64
import json
import secrets
import uuid
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from cryptography.hazmat.primitives import serialization
from jose import JWTError
from loguru import logger
from redis.asyncio import Redis
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app.core.security import decode_token
from app.db.models.biometric_key import BiometricKey
from app.db.models.user import User
from app.services.biometric_crypto import (
    InvalidBiometricSignature,
    InvalidPublicKey,
    build_message,
    load_public_key,
    verify_signature,
)
from app.services.biometric_revocation import delete_biometric_key
from app.services.pin_service import InvalidPinLoginToken, PinLocked, PinService
from app.services.token_store import TokenStore

__all__ = [
    "BiometricNotEnrolled",
    "BiometricService",
    "ChallengeExpired",
    "InvalidBiometricSignature",
    "InvalidPublicKey",
]

Purpose = Literal["enroll", "unlock", "pay"]
CHALLENGE_TTL_SECONDS = 60


class ChallengeExpired(Exception):
    pass


class BiometricNotEnrolled(Exception):
    pass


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
    def _log(event: str, user_id, device_id: str | None, outcome: str) -> None:
        logger.info(
            "biometric", event=event, user_id=str(user_id), device_id=device_id, outcome=outcome
        )

    async def create_challenge(self, *, user_id: UUID, device_id: str, purpose: Purpose) -> str:
        nonce = secrets.token_urlsafe(32)
        payload = json.dumps(
            {"purpose": purpose, "user_id": str(user_id), "device_id": device_id}
        )
        await self._redis.set(
            self._chal_key(nonce), payload, ex=CHALLENGE_TTL_SECONDS, nx=True
        )
        return nonce

    async def user_id_for_unlock_challenge(self, *, refresh_token: str) -> UUID:
        """Decode + typ check only (no replay/revocation checks): the unlock
        call itself performs the full gate before any token is issued."""
        try:
            payload = decode_token(refresh_token)
        except JWTError:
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
    ) -> BiometricKey:
        await self._pin.verify_async(user_id=user.id, pin=pin)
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
            row = BiometricKey(user_id=user.id, device_id=device_id,
                               public_key=canonical, platform=platform,
                               key_id=uuid.uuid4(), enrolled_at=datetime.now(UTC))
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
        self, *, event: str, purpose: Purpose, user: User, device_id: str,
        nonce: str, signature_b64: str,
    ) -> None:
        if await self._pin.is_locked(user.id):
            self._log(event, user.id, device_id, "pin_locked")
            raise PinLocked()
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
        await self._verify_with_key(
            event="unlock", purpose="unlock", user=user, device_id=device_id,
            nonce=nonce, signature_b64=signature_b64,
        )
        row = self.get_key(user_id=user.id)
        if row is None:  # revoked between verify and read: fail closed
            raise BiometricNotEnrolled()
        key_id = row.key_id
        access, refresh = await self._pin.rotate_after_login(
            token_store=token_store, user_id_str=uid, old_jti=jti, grace_pair=grace
        )
        return access, refresh, key_id

    def status_for_device(self, *, user_id: UUID, device_id: str) -> UUID | None:
        """key_id when this device holds the user's biometric row, else None."""
        row = self.get_key(user_id=user_id)
        if row is None or row.device_id != device_id:
            return None
        return row.key_id

    async def verify_for_payment(
        self, *, user: User, device_id: str, nonce: str, signature_b64: str
    ) -> str:
        await self._verify_with_key(
            event="pay", purpose="pay", user=user, device_id=device_id,
            nonce=nonce, signature_b64=signature_b64,
        )
        return self._pin.mint_pin_token(user.id)

    def revoke(self, *, user_id: UUID) -> None:
        delete_biometric_key(self._db, user_id)
        self._db.commit()
        self._log("revoke", user_id, None, "success")
