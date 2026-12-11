"""Admin flags on transactions (AML plan Task 6b, section 4.2).

A flag marks a transaction for attention (``suspicious``, ``review``,
``customer_dispute``, ``other``) with a reason. It shows on the admin list and
detail and is never customer-visible. Clearing keeps the row (``cleared_at``),
so the history of who flagged what stays readable.
"""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base

FLAG_TYPES = ("suspicious", "review", "customer_dispute", "other")


def _now() -> datetime:
    return datetime.now(UTC)


class TransactionFlag(Base):
    __tablename__ = "transaction_flags"
    __table_args__ = (
        CheckConstraint(
            "flag_type IN ('suspicious', 'review', 'customer_dispute', 'other')",
            name="ck_tx_flags_type",
        ),
        Index("ix_tx_flags_tx_cleared", "transaction_id", "cleared_at"),
        Index("ix_tx_flags_created", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    transaction_id = Column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="CASCADE"), nullable=False
    )
    flag_type = Column(String(24), nullable=False)
    reason = Column(Text, nullable=False)
    set_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=False
    )
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)
    cleared_at = Column(DateTime(timezone=True), nullable=True)
    cleared_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    clear_reason = Column(Text, nullable=True)
