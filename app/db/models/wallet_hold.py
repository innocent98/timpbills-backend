"""Holds on money already in a wallet (AML plan Task 6b, section 4.2).

Available balance = balance minus the active holds. A partial hold stops
exactly the disputed amount instead of locking the whole wallet. Enforcement is
local (Anchor has no lien or post-no-debit control, Q3): every outbound path
checks ``WalletService.available_balance`` before money leaves.

A hold is active while ``released_at`` is null and ``expires_at`` is null or in
the future. ``notify`` decides whether the customer sees a neutral "amount on
hold" line (never a reason: tipping off).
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
)
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base


def _now() -> datetime:
    return datetime.now(UTC)


class WalletHold(Base):
    __tablename__ = "wallet_holds"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_wallet_holds_amount_positive"),
        Index("ix_wallet_holds_user_released", "user_id", "released_at"),
        Index("ix_wallet_holds_created", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    amount = Column(Numeric(14, 2), nullable=False)
    reason_code = Column(String(32), nullable=False)
    note = Column(Text, nullable=True)
    case_id = Column(UUID(as_uuid=True), nullable=True)
    notify = Column(Boolean, nullable=False, default=True)
    placed_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=False
    )
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    released_at = Column(DateTime(timezone=True), nullable=True)
    released_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    release_reason = Column(Text, nullable=True)
