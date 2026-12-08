"""Anchor book transfer outbox: one row per wallet movement that must be
mirrored as an Anchor book transfer between a user's account and the Master.

The row is written in the same DB transaction as the ledger change, then a
worker sends it to Anchor and walks the status. ``last_error`` holds an
outcome code only, never a provider response body.
"""

import uuid

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin
from app.db.models._enums import BookDirection, BookPurpose, BookStatus

__all__ = ["AnchorBookTransfer", "BookDirection", "BookPurpose", "BookStatus"]


class AnchorBookTransfer(Base, TimestampMixin):
    __tablename__ = "anchor_book_transfers"
    __table_args__ = (
        UniqueConstraint("transaction_id", "direction", name="uq_book_transfer_tx_direction"),
        UniqueConstraint("base_reference", name="uq_anchor_book_transfers_base_reference"),
        UniqueConstraint("anchor_transfer_id", name="uq_anchor_book_transfers_anchor_transfer_id"),
        CheckConstraint("amount_kobo > 0", name="ck_book_transfer_amount_positive"),
        Index("ix_book_transfer_status_next", "status", "next_attempt_at"),
        CheckConstraint(
            "(direction <> 'transfer') OR "
            "(counterparty_user_id IS NOT NULL AND counterparty_user_id <> user_id)",
            name="ck_book_transfer_counterparty",
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    transaction_id = Column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    direction = Column(Enum(BookDirection, name="book_direction_enum"), nullable=False)
    purpose = Column(Enum(BookPurpose, name="book_purpose_enum"), nullable=False)
    status = Column(Enum(BookStatus, name="book_status_enum"), nullable=False)
    amount_kobo = Column(BigInteger, nullable=False)
    base_reference = Column(String(64), nullable=False)
    last_attempt = Column(Integer, nullable=False, default=0, server_default="0")
    anchor_transfer_id = Column(String, nullable=True)
    failure_reason = Column(String(60), nullable=True)
    last_error = Column(String(120), nullable=True)
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    alerted_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    counterparty_user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    recipient_transaction_id = Column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=True,
    )
