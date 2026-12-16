"""Payment holds, standing payment reviews and step-up grants (AML plan Task 6b,
section 4.2: "Hold before money leaves").

A hold is a **pause, not a payment**: when the transaction gate answers
``hold`` nothing is created or debited. A ``transaction_holds`` row records the
payment's fingerprint (user, rail, amount, counterparty key) so a reviewer can
release or block it. A release lets exactly that fingerprint through once
within 24 hours (Review Focus 5); the customer still enters their PIN and
sends it again, so we never execute a payment on their behalf.

``payment_reviews`` is a standing instruction placed by compliance ("hold this
user's payments from this amount for review"): the stored fact the gate reads
before any rule. ``step_up_grants`` are the one-time tokens of the customer's
own step-up policy (Night Shield, Large amount check; N18), bound to the same
fingerprint as a release.
"""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base

HOLD_STATUSES = ("pending", "released", "blocked")
HOLD_SOURCES = ("payment_review", "rule", "watchlist")
STEP_UP_STATUSES = ("issued", "verified", "used")


def _now() -> datetime:
    return datetime.now(UTC)


class TransactionHold(Base):
    __tablename__ = "transaction_holds"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'released', 'blocked')", name="ck_tx_holds_status"),
        CheckConstraint(
            "source IN ('payment_review', 'rule', 'watchlist')", name="ck_tx_holds_source"
        ),
        CheckConstraint("amount > 0", name="ck_tx_holds_amount_positive"),
        # One open hold per fingerprint: a resend under a new idempotency key
        # finds the same hold instead of making a second one (backend-gaps 20.1).
        Index(
            "uq_tx_holds_pending_fingerprint",
            "fingerprint",
            unique=True,
            postgresql_where=text("status = 'pending'"),
            sqlite_where=text("status = 'pending'"),
        ),
        Index("ix_tx_holds_status_created", "status", "created_at"),
        Index("ix_tx_holds_user_created", "user_id", "created_at"),
        Index("ix_tx_holds_fingerprint_status", "fingerprint", "status"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    reference = Column(String(24), nullable=False, unique=True)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    rail = Column(String(32), nullable=False)
    amount = Column(Numeric(14, 2), nullable=False)
    counterparty_key = Column(String(80), nullable=True)
    counterparty_name = Column(String(140), nullable=True)
    fingerprint = Column(String(64), nullable=False)
    source = Column(String(16), nullable=False)
    rule_code = Column(String(16), nullable=True)
    payment_review_id = Column(
        UUID(as_uuid=True), ForeignKey("payment_reviews.id", ondelete="RESTRICT"), nullable=True
    )
    status = Column(String(16), nullable=False, default="pending")
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)
    decided_at = Column(DateTime(timezone=True), nullable=True)
    decided_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    decision_reason = Column(Text, nullable=True)
    notify = Column(Boolean, nullable=True)  # was the customer told of the decision
    release_expires_at = Column(DateTime(timezone=True), nullable=True)
    release_used_at = Column(DateTime(timezone=True), nullable=True)


class PaymentReview(Base):
    """Standing instruction: hold this user's outgoing payments of at least
    ``min_amount`` for review, until ``ends_at`` or until ended by an admin."""

    __tablename__ = "payment_reviews"
    __table_args__ = (
        CheckConstraint("min_amount >= 0", name="ck_payment_reviews_min_amount"),
        Index("ix_payment_reviews_user_ended", "user_id", "ended_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    min_amount = Column(Numeric(14, 2), nullable=False, default=0)
    reason_code = Column(String(32), nullable=False)
    note = Column(Text, nullable=True)
    case_id = Column(UUID(as_uuid=True), nullable=True)
    placed_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=False
    )
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)
    ends_at = Column(DateTime(timezone=True), nullable=True)
    ended_at = Column(DateTime(timezone=True), nullable=True)
    ended_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    end_reason = Column(Text, nullable=True)


class StepUpGrant(Base):
    """A one-time step-up token (the token itself is never stored, only its
    sha256). Bound to a fingerprint, not to an idempotency key, so a resend
    after a PIN re-entry reuses it (backend-gaps 20.3); single use."""

    __tablename__ = "step_up_grants"
    __table_args__ = (
        CheckConstraint(
            "status IN ('issued', 'verified', 'used')", name="ck_step_up_grants_status"
        ),
        Index("ix_step_up_grants_user_created", "user_id", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    token_hash = Column(String(64), nullable=False, unique=True)
    fingerprint = Column(String(64), nullable=False)
    methods = Column(String(64), nullable=False)
    status = Column(String(16), nullable=False, default="issued")
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    used_at = Column(DateTime(timezone=True), nullable=True)
    # N18: which protection asked ("night_shield" | "large_amount") and the
    # Dojah reference minted for this challenge by ``/step-up/{id}/start``
    # (the only reference ``/complete`` accepts for it).
    reason = Column(String(32), nullable=True)
    provider_reference = Column(String(64), nullable=True, unique=True)
