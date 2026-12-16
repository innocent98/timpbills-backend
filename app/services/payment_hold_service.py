"""Admin actions on payment holds and standing payment reviews (AML plan
Task 6b, section 4.2).

* **release**: the held fingerprint may pass the gate once within 24 hours.
  Nothing is executed for the customer: they send it again with their PIN.
* **block**: the hold is closed; the same fingerprint is refused for 24 hours
  and the customer is told only that the transfer cannot be completed.
* **payment review**: a standing instruction that holds the user's outgoing
  payments of at least ``min_amount`` until it ends. This is the stored fact
  the gate reads first; AML rules (Task 7) and the watch list (Task 10) are the
  other sources of holds.

Each write flushes and records its audit row in the same transaction; the
caller commits.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.db.models.admin_user import AdminUser
from app.db.models.transaction_hold import PaymentReview, TransactionHold
from app.db.models.user import User
from app.services.admin_audit_service import AdminAuditService
from app.services.transaction_gate import RELEASE_WINDOW
from app.services.wallet_hold_service import (
    HOLD_REASON_CODES,
    NOTE_MAX,
    WalletHoldError,
    _amount,
    _aware,
    _note,
)

REVIEW_MAX_DAYS = 90


def _iso(dt: datetime | None) -> str | None:
    return _aware(dt).isoformat() if dt is not None else None


def payment_hold_dict(h: TransactionHold, *, now: datetime | None = None) -> dict:
    """Admin view of a payment hold. ``counterparty_key`` is a keyed hash or a
    user id, never an account number."""
    now = now or datetime.now(UTC)
    release_state = None
    if h.status == "released":
        if h.release_used_at is not None:
            release_state = "used"
        elif _aware(h.release_expires_at) and _aware(h.release_expires_at) > now:
            release_state = "open"
        else:
            release_state = "expired"
    return {
        "id": str(h.id),
        "kind": "payment",
        "reference": h.reference,
        "user_id": str(h.user_id),
        "rail": h.rail,
        "amount": str(Decimal(h.amount).quantize(Decimal("0.01"))),
        "counterparty_key": h.counterparty_key,
        "counterparty_name": h.counterparty_name,
        "source": h.source,
        "rule_code": h.rule_code,
        "payment_review_id": str(h.payment_review_id) if h.payment_review_id else None,
        "status": h.status,
        "release_state": release_state,
        "created_at": _iso(h.created_at),
        "decided_at": _iso(h.decided_at),
        "decided_by": str(h.decided_by) if h.decided_by else None,
        "decision_reason": h.decision_reason,
        "notify": h.notify,
        "release_expires_at": _iso(h.release_expires_at),
        "release_used_at": _iso(h.release_used_at),
    }


def review_dict(r: PaymentReview, *, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    ends = _aware(r.ends_at)
    active = r.ended_at is None and (ends is None or ends > now)
    return {
        "id": str(r.id),
        "user_id": str(r.user_id),
        "min_amount": str(Decimal(r.min_amount or 0).quantize(Decimal("0.01"))),
        "reason_code": r.reason_code,
        "note": r.note,
        "case_id": str(r.case_id) if r.case_id else None,
        "status": "active" if active else "ended",
        "placed_by": str(r.placed_by),
        "created_at": _iso(r.created_at),
        "ends_at": _iso(r.ends_at),
        "ended_at": _iso(r.ended_at),
        "ended_by": str(r.ended_by) if r.ended_by else None,
        "end_reason": r.end_reason,
    }


def _reason(reason: str | None) -> str:
    reason = (reason or "").strip()
    if not 3 <= len(reason) <= NOTE_MAX:
        raise WalletHoldError(
            "HOLD_NOTE_REQUIRED", 422, "A reason of 3 to 1000 characters is required."
        )
    return reason


def find_hold(db: Session, ref: str, *, lock: bool = False) -> TransactionHold:
    q = db.query(TransactionHold)
    if ref.upper().startswith("HLD"):
        q = q.filter(TransactionHold.reference == ref.upper())
    else:
        try:
            q = q.filter(TransactionHold.id == UUID(ref))
        except (TypeError, ValueError):
            raise WalletHoldError("HOLD_NOT_FOUND", 404, "Hold not found") from None
    if lock:
        q = q.with_for_update().execution_options(populate_existing=True)
    hold = q.first()
    if hold is None:
        raise WalletHoldError("HOLD_NOT_FOUND", 404, "Hold not found")
    return hold


class PaymentHoldService:
    @staticmethod
    def _decide(
        db: Session,
        *,
        actor: AdminUser,
        ref: str,
        to_status: str,
        reason: str | None,
        notify: bool,
        request: Any,
        now: datetime | None,
    ) -> TransactionHold:
        now = now or datetime.now(UTC)
        reason = _reason(reason)
        hold = find_hold(db, ref, lock=True)
        if hold.status != "pending":
            raise WalletHoldError(
                "HOLD_NOT_PENDING",
                409,
                "This hold has already been decided.",
                {"status": hold.status},
            )
        hold.status = to_status
        hold.decided_at = now
        hold.decided_by = actor.id
        hold.decision_reason = reason
        hold.notify = notify
        if to_status == "released":
            hold.release_expires_at = now + RELEASE_WINDOW
        db.flush()
        AdminAuditService.record(
            db,
            actor=actor,
            action="payment.release" if to_status == "released" else "payment.block",
            target_type="payment_hold",
            target_id=hold.reference,
            before={"status": "pending"},
            after={
                "status": to_status,
                "user_id": str(hold.user_id),
                "rail": hold.rail,
                "amount": str(hold.amount),
                "notify": notify,
                "release_expires_at": _iso(hold.release_expires_at),
            },
            reason=reason,
            request=request,
        )
        return hold

    @staticmethod
    def release(
        db: Session,
        *,
        actor: AdminUser,
        ref: str,
        reason: str | None,
        notify: bool = True,
        request: Any = None,
        now: datetime | None = None,
    ) -> TransactionHold:
        return PaymentHoldService._decide(
            db,
            actor=actor,
            ref=ref,
            to_status="released",
            reason=reason,
            notify=notify,
            request=request,
            now=now,
        )

    @staticmethod
    def block(
        db: Session,
        *,
        actor: AdminUser,
        ref: str,
        reason: str | None,
        notify: bool = True,
        request: Any = None,
        now: datetime | None = None,
    ) -> TransactionHold:
        return PaymentHoldService._decide(
            db,
            actor=actor,
            ref=ref,
            to_status="blocked",
            reason=reason,
            notify=notify,
            request=request,
            now=now,
        )

    @staticmethod
    def place_review(
        db: Session,
        *,
        actor: AdminUser,
        user_id: UUID,
        min_amount: Any,
        reason_code: str,
        note: str | None,
        ends_at: datetime | None = None,
        case_id: UUID | None = None,
        request: Any = None,
        now: datetime | None = None,
    ) -> PaymentReview:
        now = now or datetime.now(UTC)
        floor = Decimal("0.00") if min_amount in (None, "", 0, "0") else _amount(min_amount)
        if reason_code not in HOLD_REASON_CODES:
            raise WalletHoldError(
                "HOLD_REASON_INVALID",
                422,
                "Pick a reason from the list.",
                {"allowed": list(HOLD_REASON_CODES)},
            )
        note = _note(note, required=(reason_code == "other"))
        ends_at = _aware(ends_at)
        if ends_at is not None and not now < ends_at <= now + timedelta(days=REVIEW_MAX_DAYS):
            raise WalletHoldError(
                "HOLD_EXPIRY_INVALID",
                422,
                f"The end must be in the future and within {REVIEW_MAX_DAYS} days.",
            )
        user = (
            db.query(User)
            .filter(User.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
            .first()
        )
        if user is None:
            raise WalletHoldError("USER_NOT_FOUND", 404, "User not found")
        for r in db.query(PaymentReview).filter(
            PaymentReview.user_id == user_id, PaymentReview.ended_at.is_(None)
        ):
            if review_dict(r, now=now)["status"] == "active":
                raise WalletHoldError(
                    "REVIEW_ALREADY_ACTIVE",
                    409,
                    "This user's payments are already held for review. End that first.",
                    {"review_id": str(r.id)},
                )
        review = PaymentReview(
            user_id=user_id,
            min_amount=floor,
            reason_code=reason_code,
            note=note,
            case_id=case_id,
            placed_by=actor.id,
            created_at=now,
            ends_at=ends_at,
        )
        db.add(review)
        db.flush()
        AdminAuditService.record(
            db,
            actor=actor,
            action="payment.review.place",
            target_type="user",
            target_id=str(user_id),
            after={
                "review_id": str(review.id),
                "min_amount": str(floor),
                "reason_code": reason_code,
                "ends_at": _iso(ends_at),
            },
            reason=f"{reason_code}: {note}" if note else reason_code,
            request=request,
        )
        return review

    @staticmethod
    def end_review(
        db: Session,
        *,
        actor: AdminUser,
        review_id: UUID,
        reason: str | None,
        request: Any = None,
        now: datetime | None = None,
    ) -> PaymentReview:
        now = now or datetime.now(UTC)
        reason = _reason(reason)
        review = (
            db.query(PaymentReview)
            .filter(PaymentReview.id == review_id)
            .with_for_update()
            .execution_options(populate_existing=True)
            .first()
        )
        if review is None:
            raise WalletHoldError("REVIEW_NOT_FOUND", 404, "Payment review not found")
        if review_dict(review, now=now)["status"] != "active":
            raise WalletHoldError("REVIEW_NOT_ACTIVE", 409, "This payment review has ended.")
        review.ended_at = now
        review.ended_by = actor.id
        review.end_reason = reason
        db.flush()
        AdminAuditService.record(
            db,
            actor=actor,
            action="payment.review.end",
            target_type="user",
            target_id=str(review.user_id),
            before={"review_id": str(review.id), "status": "active"},
            after={"review_id": str(review.id), "status": "ended"},
            reason=reason,
            request=request,
        )
        return review
