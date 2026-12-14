"""Admin broadcasts (spec 2026-12-14): the message and its recipient ledger.

``broadcast_recipients`` is frozen when sending starts. One row per user makes
the send resumable and countable, and carries the promotion weekly cap.
"""

import uuid

from sqlalchemy import Column, DateTime, ForeignKey, Index, SmallInteger, String
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin


def _admin_fk(nullable: bool = True) -> Column:
    return Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=nullable
    )


class Broadcast(TimestampMixin, Base):
    __tablename__ = "broadcasts"
    __table_args__ = (Index("ix_broadcasts_status", "status"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    type = Column(String(16), nullable=False)  # announcement | promotion
    title = Column(String(65), nullable=False)
    body = Column(String(240), nullable=False)
    destination = Column(String(32), nullable=True)
    status = Column(String(20), nullable=False, default="draft", server_default="draft")
    # None: send as soon as it is approved.
    scheduled_at = Column(DateTime(timezone=True), nullable=True)
    created_by = _admin_fk(nullable=False)
    approval_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_approvals.id", ondelete="SET NULL"), nullable=True
    )
    approved_by = _admin_fk()
    approved_at = Column(DateTime(timezone=True), nullable=True)
    test_sent_at = Column(DateTime(timezone=True), nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_by = _admin_fk()
    cancel_reason = Column(String(500), nullable=True)


class BroadcastRecipient(Base):
    __tablename__ = "broadcast_recipients"
    __table_args__ = (
        Index("ix_broadcast_recipients_status", "broadcast_id", "status"),
        Index("ix_broadcast_recipients_user_claimed", "user_id", "claimed_at"),
    )

    broadcast_id = Column(
        UUID(as_uuid=True), ForeignKey("broadcasts.id", ondelete="CASCADE"), primary_key=True
    )
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    status = Column(String(16), nullable=False, default="pending", server_default="pending")
    # Set when the inbox entry is written; counts toward the weekly promotion cap.
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    # Times it was put back after FCM accepted nothing.
    attempts = Column(SmallInteger, nullable=False, default=0, server_default="0")
