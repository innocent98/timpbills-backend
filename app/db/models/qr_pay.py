"""Timpbills QR (scan to pay): per-user code state, request QRs, and the
business name audit trail. Plan: docs/superpowers/plans/2026-12-10-scan-to-pay.md.

Codes themselves are never stored: a personal or business code is sealed from
the user id and the epoch here, a request code from the request id.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin

__all__ = ["QrBusinessNameEvent", "QrPaymentRequest", "QrProfile", "QrRequestStatus"]


class QrRequestStatus:
    pending = "pending"
    paying = "paying"
    paid = "paid"
    cancelled = "cancelled"
    expired = "expired"
    ALL = (pending, paying, paid, cancelled, expired)


class QrProfile(Base, TimestampMixin):
    """One row per user, created on first use. Bumping an epoch kills every
    code sealed with the old value ("reset my code")."""

    __tablename__ = "qr_profiles"
    __table_args__ = (
        CheckConstraint("personal_epoch BETWEEN 0 AND 65535", name="ck_qr_profile_personal_epoch"),
        CheckConstraint("business_epoch BETWEEN 0 AND 65535", name="ck_qr_profile_business_epoch"),
    )

    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    personal_epoch = Column(Integer, nullable=False, default=0, server_default="0")
    business_epoch = Column(Integer, nullable=False, default=0, server_default="0")
    business_name = Column(String(40), nullable=True)
    business_name_set_at = Column(DateTime(timezone=True), nullable=True)


class QrPaymentRequest(Base, TimestampMixin):
    """A request QR: a set amount, paid once, 15 minutes. Expiry is lazy. A
    ``paying`` row is settled from ``transaction_id`` whenever it is read."""

    __tablename__ = "qr_payment_requests"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_qr_request_amount_positive"),
        CheckConstraint(
            "status IN ('pending', 'paying', 'paid', 'cancelled', 'expired')",
            name="ck_qr_request_status",
        ),
        CheckConstraint(
            "payer_id IS NULL OR payer_id <> requester_id", name="ck_qr_request_not_self"
        ),
        Index("ix_qr_requests_requester_status", "requester_id", "status"),
        Index("ix_qr_requests_requester_created", "requester_id", "created_at"),
        # One transfer settles at most one request.
        Index(
            "uq_qr_requests_transaction",
            "transaction_id",
            unique=True,
            postgresql_where=text("transaction_id IS NOT NULL"),
            sqlite_where=text("transaction_id IS NOT NULL"),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    requester_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    business = Column(Boolean, nullable=False, default=False, server_default="false")
    # A merchant request (business plan 4.6): paid into this verified
    # business's own account, never to the requester's personal wallet.
    business_id = Column(
        UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=True
    )
    amount = Column(Numeric(18, 2), nullable=False)
    status = Column(
        String(16), nullable=False, default=QrRequestStatus.pending, server_default="pending"
    )
    expires_at = Column(DateTime(timezone=True), nullable=False)
    payer_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    paying_since = Column(DateTime(timezone=True), nullable=True)
    transaction_id = Column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=True
    )
    paid_at = Column(DateTime(timezone=True), nullable=True)
    resolved_at = Column(DateTime(timezone=True), nullable=True)


class QrBusinessNameEvent(Base):
    """Append-only: every set, change, removal and admin clear of a business name."""

    __tablename__ = "qr_business_name_events"
    __table_args__ = (
        CheckConstraint("actor IN ('user', 'admin')", name="ck_qr_business_name_event_actor"),
        Index("ix_qr_business_name_events_user", "user_id", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    old_name = Column(String(40), nullable=True)
    new_name = Column(String(40), nullable=True)
    actor = Column(String(8), nullable=False)
    admin_id = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
    )
