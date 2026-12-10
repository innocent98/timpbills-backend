"""The customer's face check that answers a 428 ``STEP_UP_REQUIRED`` (N18).

Flow (the one contract, matching the app's ``security_contract_json.dart``):

1. A money call answers 428 with ``details.step_up_id``: an opaque one-time id
   the transaction gate issued (``step_up_grants``, bound to user, rail,
   amount and recipient; 10 minutes).
2. ``POST /step-up/{id}/start`` mints a fresh Dojah reference for this
   challenge and returns the step-up widget config. Calling it again replaces
   the reference (the old one is no longer accepted).
3. The app runs the widget with that reference.
4. ``POST /step-up/{id}/complete`` with the reference: the backend fetches the
   result from Dojah itself and passes it ONLY when
   * the reference is the one minted for THIS challenge of THIS user,
   * Dojah's result carries the same reference and is completed,
   * liveness passed, and
   * the face match score is at least ``DOJAH_FACE_MATCH_THRESHOLD`` and the
     BVN it matched is the one bound to this user at KYC (blind index), never
     a BVN the widget or the app supplied.
   A pass rotates the challenge to a NEW token (the 428 id never pays),
   valid 5 minutes, single use. Each Dojah reference is judged once
   (``step_up_attempts.provider_reference`` is unique).
5. The app resends the SAME request with ``X-Step-Up-Token`` and the same
   Idempotency-Key; the gate consumes the token.

Fails closed everywhere: no widget id, no BVN on the user, Dojah down or an
unreadable result all refuse, and there is no OTP fallback. Five failed checks
in 15 minutes lock step-up for 30 minutes (``step_up_lockout``). An admin hold
is decided before the step-up in the gate, so a passed check never releases a
held payment.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.core.pii_crypto import blind_index, decrypt_pii
from app.db.models.customer_security import SecurityEvent, StepUpAttempt
from app.db.models.transaction_hold import StepUpGrant
from app.db.models.user import User
from app.integrations.dojah.step_up import (
    StepUpCheckResult,
    StepUpProvider,
    remember,
    using_fake_step_up,
)
from app.services.step_up_lockout import MAX_FAILURES, attempts_left, lock_until
from app.services.transaction_gate import STEP_UP_VERIFIED_TTL


class StepUpError(Exception):
    status = 400
    code = ""
    message = ""

    def details(self) -> dict | None:
        return None


class StepUpNotFound(StepUpError):
    status, code = 404, "STEP_UP_NOT_FOUND"
    message = "This check has expired. Please try the payment again."


class StepUpLocked(StepUpError):
    status, code = 423, "STEP_UP_LOCKED"
    message = "Too many checks did not go through. Please try again in 30 minutes."

    def __init__(self, locked_until: datetime) -> None:
        super().__init__(self.code)
        self.locked_until = locked_until

    def details(self) -> dict:
        return {"locked_until": self.locked_until.isoformat()}


class StepUpFailed(StepUpError):
    status, code = 422, "STEP_UP_FAILED"
    message = "We could not confirm it is you. Please try again in good light."

    def __init__(self, attempts_left: int) -> None:
        super().__init__(self.code)
        self.attempts_left = attempts_left

    def details(self) -> dict:
        return {"attempts_left": self.attempts_left}


class StepUpPending(StepUpError):
    status, code = 409, "STEP_UP_PENDING"
    message = "Your check is still being confirmed. Please try again in a few seconds."


class StepUpUnavailable(StepUpError):
    status, code = 503, "STEP_UP_UNAVAILABLE"
    message = "We cannot run this check right now. No money moved. Please try again later."


class StepUpNeedsBvn(StepUpError):
    status, code = 409, "STEP_UP_NEEDS_BVN"
    message = "Verify your BVN first. This check matches your face to your BVN photo."


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


class StepUpService:
    def __init__(
        self, db: Session, *, provider: StepUpProvider, now: datetime | None = None
    ) -> None:
        self._db = db
        self._provider = provider
        self._now = now

    def _clock(self) -> datetime:
        return self._now or datetime.now(UTC)

    # ── start ───────────────────────────────────────────────────────────────

    def start(self, user: User, step_up_id: str) -> dict:
        now = self._clock()
        self._raise_if_locked(user.id, now)
        grant = self._open_grant(user.id, step_up_id, now)
        if not user.bvn_bidx:
            raise StepUpNeedsBvn()
        widget = settings.DOJAH_STEP_UP_WIDGET_ID
        if not (widget and settings.DOJAH_APP_ID and settings.DOJAH_PUBLIC_KEY):
            log.error("step_up_unavailable reason=widget_not_configured")
            raise StepUpUnavailable()
        reference = f"STEPUP-{secrets.token_hex(12)}"
        grant.provider_reference = reference
        self._db.commit()
        if using_fake_step_up():
            # Dev only: the fake answers with the user's own BVN, as Dojah would.
            bvn = decrypt_pii(user.bvn_ciphertext) if user.bvn_ciphertext else None
            remember(reference, id_number=bvn, marker=user.email or "")
        expires = _aware(grant.expires_at)
        return {
            "step_up_id": step_up_id,
            "app_id": settings.DOJAH_APP_ID,
            "public_key": settings.DOJAH_PUBLIC_KEY,
            "widget_id": widget,
            "reference_id": reference,
            "environment": settings.DOJAH_ENVIRONMENT,
            "methods": (grant.methods or "").split(","),
            "reason": grant.reason,
            "expires_in": max(int((expires - now).total_seconds()), 0),
            "expires_at": expires.isoformat(),
        }

    # ── complete ────────────────────────────────────────────────────────────

    async def complete(self, user: User, step_up_id: str, reference_id: str) -> str:
        now = self._clock()
        self._raise_if_locked(user.id, now)
        grant = self._open_grant(user.id, step_up_id, now)
        grant_id = grant.id
        reference_id = (reference_id or "").strip()
        expected = grant.provider_reference
        if not expected or not hmac.compare_digest(expected.encode(), reference_id.encode()):
            # Not the reference minted for this challenge: another user's or
            # another payment's result. Judged and refused without asking Dojah.
            # Never stored under its own value: that would let a foreign
            # reference block its real owner's result (unique column).
            return self._fail(user.id, grant_id, None, "reference_mismatch", now)
        if self._db.query(StepUpAttempt.id).filter_by(provider_reference=reference_id).first():
            # Only reachable for this grant's own reference after it was judged
            # (a failed result offered again): refuse without counting again.
            raise StepUpFailed(attempts_left(self._db, user.id, now))

        try:
            result = await self._provider.fetch_step_up(reference_id=reference_id)
        except Exception as exc:  # noqa: BLE001 - Dojah down: fail closed, not counted
            log.error("step_up_dojah_unavailable err=%s", type(exc).__name__)
            raise StepUpUnavailable() from None
        if result.status == "pending":
            raise StepUpPending()

        if result.status == "success" and result.match_score is None:
            # Dojah answered without a score: provider trouble (or a widget
            # not set to return one), not the customer's failure. Fail
            # closed without counting toward the lockout.
            log.error("step_up_no_match_score: check the Dojah step-up widget config")
            raise StepUpUnavailable()
        reason = self._judge(user, reference_id, result)
        if reason is not None:
            return self._fail(user.id, grant_id, reference_id, reason, now, result=result)
        return self._pass(user.id, grant_id, reference_id, now, result)

    # ── internals ───────────────────────────────────────────────────────────

    def _raise_if_locked(self, user_id: UUID, now: datetime) -> None:
        until = lock_until(self._db, user_id, now)
        if until is not None:
            raise StepUpLocked(until)

    def _open_grant(self, user_id: UUID, step_up_id: str, now: datetime) -> StepUpGrant:
        grant = (
            self._db.query(StepUpGrant)
            .filter(
                StepUpGrant.token_hash == _hash(step_up_id or ""),
                StepUpGrant.user_id == user_id,
                StepUpGrant.status == "issued",
            )
            .first()
        )
        if grant is None or _aware(grant.expires_at) <= now:
            raise StepUpNotFound()
        return grant

    @staticmethod
    def _judge(user: User, reference_id: str, r: StepUpCheckResult) -> str | None:
        if r.reference_id != reference_id:
            return "reference_mismatch"
        if r.status != "success":
            return "check_failed"
        if not r.liveness_passed:
            return "liveness_failed"
        if r.widget_id is not None and r.widget_id != settings.DOJAH_STEP_UP_WIDGET_ID:
            return "wrong_widget"
        if not r.id_verified:
            return "id_not_verified"
        if r.match_score is None:
            return "no_match_score"
        if Decimal(str(r.match_score)) < Decimal(settings.DOJAH_FACE_MATCH_THRESHOLD):
            return "face_mismatch"
        if r.verification_type not in (None, "bvn") or r.id_number is None:
            return "not_bvn"
        if not user.bvn_bidx or not hmac.compare_digest(
            blind_index(r.id_number.get_secret_value()), user.bvn_bidx
        ):
            return "bvn_mismatch"
        return None

    def _record(
        self,
        user_id: UUID,
        grant_id: UUID,
        reference_id: str,
        outcome: str,
        reason: str | None,
        now: datetime,
        result: StepUpCheckResult | None,
    ) -> bool:
        """Write the attempt in a savepoint. False when the reference was
        already judged (a reuse that raced past the earlier check)."""
        score = None
        if result is not None and result.match_score is not None:
            score = Decimal(str(result.match_score)).quantize(Decimal("0.01"))
        try:
            with self._db.begin_nested():
                self._db.add(
                    StepUpAttempt(
                        user_id=user_id,
                        grant_id=grant_id,
                        provider_reference=reference_id[:64],
                        outcome=outcome,
                        failure_reason=reason,
                        liveness_passed=None if result is None else result.liveness_passed,
                        match_score=score,
                        created_at=now,
                    )
                )
                self._db.flush()
        except IntegrityError:
            return False
        return True

    def _fail(
        self,
        user_id: UUID,
        grant_id: UUID,
        reference_id: str | None,
        reason: str,
        now: datetime,
        result: StepUpCheckResult | None = None,
    ):
        # A reference that is empty or already judged still counts as a failure
        # for the lockout: record it under a unique placeholder.
        ref = reference_id or ""
        if not ref or not self._record(user_id, grant_id, ref, "failed", reason, now, result):
            placeholder = f"x-{secrets.token_hex(12)}"
            self._record(user_id, grant_id, placeholder, "failed", reason, now, result)
        self._db.add(
            SecurityEvent(
                user_id=user_id,
                kind="step_up_failed",
                detail={"reason": reason, "grant_id": str(grant_id)},
                created_at=now,
            )
        )
        self._db.flush()
        until = lock_until(self._db, user_id, now)
        if until is not None:
            self._db.add(
                SecurityEvent(
                    user_id=user_id,
                    kind="step_up_locked",
                    detail={"locked_until": until.isoformat(), "failures": MAX_FAILURES},
                    created_at=now,
                )
            )
        self._db.commit()
        log.warning("step_up_failed reason=%s", reason)
        if until is not None:
            raise StepUpLocked(until)
        raise StepUpFailed(attempts_left(self._db, user_id, now))

    def _pass(
        self,
        user_id: UUID,
        grant_id: UUID,
        reference_id: str,
        now: datetime,
        result: StepUpCheckResult,
    ) -> str:
        if not self._record(user_id, grant_id, reference_id, "passed", None, now, result):
            # The same reference for the same check was judged a moment ago (a
            # double tap): the other request answered. Not a failure.
            self._db.rollback()
            raise StepUpNotFound()
        token = secrets.token_urlsafe(32)
        done = self._db.execute(
            update(StepUpGrant)
            .where(
                StepUpGrant.id == grant_id,
                StepUpGrant.status == "issued",
                StepUpGrant.provider_reference == reference_id,
                StepUpGrant.expires_at > now,
            )
            .values(
                status="verified",
                verified_at=now,
                token_hash=_hash(token),
                expires_at=now + STEP_UP_VERIFIED_TTL,
            )
            .execution_options(synchronize_session=False)
        ).rowcount
        self._db.expire_all()
        if done != 1:
            # Restarted (new reference) or expired while Dojah answered.
            self._db.rollback()
            raise StepUpNotFound()
        self._db.commit()
        log.info("step_up_passed grant=%s", grant_id)
        return token
