"""Authenticator-app (TOTP) second factor for admins (AML plan 4.8).

- The secret is Fernet-encrypted at rest (key derived from SECRET_KEY with its
  own label) and shown exactly once, at enrolment start.
- A code is accepted at most once: the 30 second step of the last accepted code
  is stored and any code from that step or earlier is refused (replay).
- Recovery codes (10, shown once at enrolment) are single use and stored only as
  a keyed hash.
- Five wrong codes (TOTP or recovery, counted together) lock the second factor
  for 15 minutes.
- The clock is injectable, so tests never sleep.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pyotp
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.core.pii_crypto import PiiCryptoNotConfigured, decrypt_pii, encrypt_pii
from app.db.models.admin_totp import AdminRecoveryCode, AdminTotp
from app.db.models.admin_user import AdminUser
from app.services.admin_audit_service import AdminAuditService

STEP_SECONDS = 30
RECOVERY_CODE_COUNT = 10


def _wall_clock() -> float:
    """Indirection so tests can move time without patching ``time.time`` globally."""
    return time.time()


_RELAXABLE_ENVS = frozenset({"test", "testing"})


def admin_mfa_enforced() -> bool:
    """Second factor is mandatory everywhere except ENVIRONMENT=test, where the
    ``ADMIN_MFA_REQUIRED`` flag may relax it (the unit-test suite). A deployment
    that forgot to set ENVIRONMENT (the default is "development") still enforces
    it; there is no way to switch it off in dev, staging or production."""
    if settings.ENVIRONMENT.strip().lower() in _RELAXABLE_ENVS:
        return bool(settings.ADMIN_MFA_REQUIRED)
    return True


class AdminTotpError(Exception):
    def __init__(self, code: str, status: int, message: str) -> None:
        super().__init__(code)
        self.code, self.status, self.message = code, status, message


def _cipher() -> Fernet:
    """Fallback cipher (dev and test, where no PII key ring is configured): a
    Fernet key derived from SECRET_KEY with its own label."""
    digest = hashlib.sha256(b"admin-totp-secret:" + settings.SECRET_KEY.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _encrypt_secret(secret: str) -> str:
    """With the app's PII key ring configured (``PII_ENCRYPTION_KEYS``, rotatable,
    the same ring that protects BVN and NIN) the secret is stored under it;
    without one, under the derived Fernet key."""
    if settings.PII_ENCRYPTION_KEYS and settings.PII_ENCRYPTION_KEYS.strip():
        return encrypt_pii(secret)
    return _cipher().encrypt(secret.encode()).decode()


def _decrypt_secret(token: str) -> str:
    try:
        if token.startswith("gAAAA"):  # a Fernet token
            return _cipher().decrypt(token.encode()).decode()
        return decrypt_pii(token)
    except (InvalidToken, ValueError, PiiCryptoNotConfigured):
        # SECRET_KEY or the PII ring changed since enrolment: say so plainly
        # instead of a 500, and never put key material or the token in the log.
        log.error("admin totp secret could not be decrypted (key changed?)")
        raise AdminTotpError(
            "ADMIN_2FA_UNAVAILABLE", 503,
            "Two-factor is unavailable. Ask engineering to reset it.",
        ) from None


def _normalise_recovery(code: str) -> str:
    return "".join(ch for ch in code.lower() if ch.isalnum())


def _hash_recovery(code: str) -> str:
    key = hashlib.sha256(b"admin-recovery-code:" + settings.SECRET_KEY.encode()).digest()
    return hmac.new(key, _normalise_recovery(code).encode(), hashlib.sha256).hexdigest()


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


class AdminTotpService:
    def __init__(self, db: Session, clock: Callable[[], float] | None = None) -> None:
        self._db = db
        self._clock = clock or (lambda: _wall_clock())

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._clock(), UTC)

    # ----- state ----------------------------------------------------------
    def is_enrolled(self, admin_id: Any) -> bool:
        row = self._db.get(AdminTotp, admin_id)
        return row is not None and row.confirmed_at is not None

    # ----- enrolment ------------------------------------------------------
    def start_enrolment(self, admin: AdminUser) -> dict[str, str]:
        """Create (or replace an unconfirmed) secret. Returns it once."""
        row = self._db.query(AdminTotp).filter(AdminTotp.admin_id == admin.id).with_for_update().first()
        if row is not None and row.confirmed_at is not None:
            raise AdminTotpError(
                "ADMIN_2FA_ALREADY_ENROLLED", 409,
                "Two-factor is already set up. Ask a super admin to reset it.",
            )
        secret = pyotp.random_base32()
        enc = _encrypt_secret(secret)
        if row is None:
            self._db.add(AdminTotp(admin_id=admin.id, secret_enc=enc))
        else:
            row.secret_enc = enc  # the failure count and any lock stay as they are
        self._db.commit()
        uri = pyotp.TOTP(secret).provisioning_uri(name=admin.email, issuer_name=settings.ADMIN_MFA_ISSUER)
        return {"secret": secret, "otpauth_uri": uri}

    def confirm_enrolment(self, admin: AdminUser, code: str, request: Any = None) -> list[str]:
        """Prove the first code; returns the recovery codes (shown once)."""
        row = self._locked_row(admin)
        if row is None or row.confirmed_at is not None:
            raise AdminTotpError(
                "ADMIN_2FA_NOT_STARTED", 409, "Start two-factor setup first."
            )
        self._refuse_if_locked(row)
        step = self._match_step(self._secret(row), code, None)
        if step is None:
            self._fail(admin, row, request, via="enrol")
        row.confirmed_at = self._now()
        row.last_used_step = step
        row.failed_attempts, row.locked_until = 0, None
        self._db.query(AdminRecoveryCode).filter(AdminRecoveryCode.admin_id == admin.id).delete()
        codes = [self._new_recovery_code() for _ in range(RECOVERY_CODE_COUNT)]
        for c in codes:
            self._db.add(AdminRecoveryCode(admin_id=admin.id, code_hash=_hash_recovery(c)))
        AdminAuditService.record(
            self._db, actor=admin, action="admin.2fa_enrolled", target_type="admin",
            target_id=str(admin.id), request=request,
        )
        self._db.commit()
        return codes

    # ----- verification ---------------------------------------------------
    def verify(
        self, admin: AdminUser, *, code: str | None = None, recovery_code: str | None = None,
        request: Any = None,
    ) -> str:
        """Accept one TOTP code or one recovery code. Returns ``"totp"`` or
        ``"recovery"``; raises ``AdminTotpError`` (401 invalid, 423 locked)."""
        if bool(code) == bool(recovery_code):
            raise AdminTotpError("ADMIN_2FA_INVALID", 401, "Enter your authenticator code.")
        row = self._locked_row(admin)
        if row is None or row.confirmed_at is None:
            raise AdminTotpError("ADMIN_2FA_NOT_ENROLLED", 409, "Two-factor is not set up.")
        self._refuse_if_locked(row)
        if code:
            step = self._match_step(self._secret(row), code, row.last_used_step)
            if step is None:
                self._fail(admin, row, request, via="totp")
            row.last_used_step = step
            row.failed_attempts, row.locked_until = 0, None
            self._db.commit()
            return "totp"
        used = self._db.execute(
            update(AdminRecoveryCode)
            .where(
                AdminRecoveryCode.admin_id == admin.id,
                AdminRecoveryCode.code_hash == _hash_recovery(recovery_code or ""),
                AdminRecoveryCode.used_at.is_(None),
            )
            .values(used_at=self._now())
        )
        if used.rowcount != 1:
            self._fail(admin, row, request, via="recovery")
        row.failed_attempts, row.locked_until = 0, None
        remaining = (
            self._db.query(AdminRecoveryCode)
            .filter(AdminRecoveryCode.admin_id == admin.id, AdminRecoveryCode.used_at.is_(None))
            .count()
        )
        AdminAuditService.record(
            self._db, actor=admin, action="admin.2fa_recovery_used", target_type="admin",
            target_id=str(admin.id), after={"remaining": remaining}, request=request,
        )
        self._db.commit()
        return "recovery"

    def recovery_codes_remaining(self, admin_id: Any) -> int:
        return (
            self._db.query(AdminRecoveryCode)
            .filter(AdminRecoveryCode.admin_id == admin_id, AdminRecoveryCode.used_at.is_(None))
            .count()
        )

    def reset(self, admin: AdminUser) -> None:
        """Remove the secret and recovery codes (the admin enrols again on next
        sign-in). The caller audits and commits; used by the approvals PR."""
        self._db.query(AdminRecoveryCode).filter(AdminRecoveryCode.admin_id == admin.id).delete()
        self._db.query(AdminTotp).filter(AdminTotp.admin_id == admin.id).delete()

    # ----- internals ------------------------------------------------------
    def _locked_row(self, admin: AdminUser) -> AdminTotp | None:
        return (
            self._db.query(AdminTotp).filter(AdminTotp.admin_id == admin.id).with_for_update().first()
        )

    @staticmethod
    def _secret(row: AdminTotp) -> str:
        return _decrypt_secret(row.secret_enc)

    def _match_step(self, secret: str, code: str, last_used: int | None) -> int | None:
        code = "".join(ch for ch in (code or "") if ch.isdigit())
        if len(code) != 6:
            return None
        now_step = int(self._clock() // STEP_SECONDS)
        totp = pyotp.TOTP(secret, interval=STEP_SECONDS)
        found: int | None = None
        for step in (now_step - 1, now_step, now_step + 1):  # +-30 s clock drift
            if hmac.compare_digest(totp.at(step * STEP_SECONDS), code):
                found = step
        if found is None or (last_used is not None and found <= last_used):
            return None
        return found

    def _refuse_if_locked(self, row: AdminTotp) -> None:
        until = _aware(row.locked_until)
        if until is not None and until > self._now():
            self._db.rollback()
            raise AdminTotpError(
                "ADMIN_2FA_LOCKED", 423,
                "Too many wrong codes. Try again in a few minutes.",
            )

    def _fail(self, admin: AdminUser, row: AdminTotp, request: Any, *, via: str) -> None:
        """Count a wrong code, lock after the limit, commit, then raise."""
        row.failed_attempts = (row.failed_attempts or 0) + 1
        limit = settings.ADMIN_MFA_LOCKOUT_ATTEMPTS
        locked = row.failed_attempts >= limit
        after: dict[str, Any] = {"via": via}
        if locked:
            # The count is NOT reset at a lock; only a correct code clears it. Every
            # wrong guess after the first lock therefore re-locks for twice as long
            # (15 min, 30 min, 1 h ... capped at 24 h), so guessing slows to a crawl
            # instead of 5 tries every 15 minutes for ever.
            seconds = min(
                settings.ADMIN_MFA_LOCKOUT_SECONDS * 2 ** (row.failed_attempts - limit), 24 * 3600
            )
            row.locked_until = self._now() + timedelta(seconds=seconds)
            after["lock_seconds"] = seconds
            after["failures"] = row.failed_attempts
        AdminAuditService.record(
            self._db, actor=admin, action="admin.2fa_locked" if locked else "admin.2fa_failed",
            target_type="admin", target_id=str(admin.id), after=after, request=request,
        )
        self._db.commit()
        raise AdminTotpError("ADMIN_2FA_INVALID", 401, "That code is not valid.")

    @staticmethod
    def _new_recovery_code() -> str:
        raw = secrets.token_hex(5)  # 10 hex characters, 40 bits, single use
        return f"{raw[:5]}-{raw[5:]}"
