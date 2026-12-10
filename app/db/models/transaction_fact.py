"""Monitoring facts for one transaction (AML plan Task 6a, section 4.2).

A side table, so the hot ``transactions`` table is not altered. One row per
transaction, written in the same database transaction as the row itself by
``TransactionService``; the backfill script derives rows for older ones.

``counterparty_key`` is ``user:<uuid>`` for another Timpbills user or
``bank:<hmac>`` for a bank account: a keyed hash of the account number, so a
full account number is never stored here or returned from it, yet the same
account matches across outbound and inbound rows and admin search can hash a
typed number. ``counterparty_mask`` keeps the last four digits for display.
"""

from datetime import UTC, datetime

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base


class TransactionFact(Base):
    __tablename__ = "transaction_facts"
    __table_args__ = (
        CheckConstraint("direction IN ('in', 'out', 'internal')", name="ck_tx_facts_direction"),
        CheckConstraint("source IN ('live', 'backfill')", name="ck_tx_facts_source"),
        Index("ix_tx_facts_counterparty_created", "counterparty_key", "created_at"),
        Index("ix_tx_facts_user_counterparty", "user_id", "counterparty_key"),
        Index("ix_tx_facts_device_created", "device_id", "created_at"),
        Index("ix_tx_facts_ip_created", "ip_address", "created_at"),
    )

    transaction_id = Column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    # Copied from the transaction so window queries need no join.
    created_at = Column(DateTime(timezone=True), nullable=False)
    direction = Column(String(8), nullable=False)
    counterparty_key = Column(String(80), nullable=True)
    counterparty_name = Column(String(140), nullable=True)
    counterparty_mask = Column(String(24), nullable=True)
    device_id = Column(String(64), nullable=True)
    ip_address = Column(String(45), nullable=True)
    app_build = Column(Integer, nullable=True)
    app_platform = Column(String(16), nullable=True)
    source = Column(String(8), nullable=False, default="live")
    recorded_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))
