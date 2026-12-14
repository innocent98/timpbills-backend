"""In-app notifications inbox (UI gap 16).

One row per user-facing event, written by ``NotificationService.dispatch``
with the same title and body as the push, whether or not the push was allowed
or reached a device. Distinct from ``notification_logs``, which is the
per-channel delivery audit (one row per email / push attempt).
"""

import uuid

from sqlalchemy import Column, DateTime, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin


class InboxNotification(TimestampMixin, Base):
    __tablename__ = "notifications"
    __table_args__ = (
        # Newest-first keyset paging per user.
        Index("ix_notifications_user_created", "user_id", "created_at", "id"),
        # Unread badge: tiny index, only unread rows.
        Index(
            "ix_notifications_user_unread",
            "user_id",
            postgresql_where=text("read_at IS NULL"),
            sqlite_where=text("read_at IS NULL"),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # NotificationEvent value, e.g. "bill_success": the app's deep-link switch.
    event = Column(String(64), nullable=False)
    title = Column(String(200), nullable=False)
    body = Column(Text, nullable=False)
    # Transaction / request reference for the deep link; null when none.
    reference = Column(String(128), nullable=True)
    # App screen code a broadcast opens (spec 2026-12-14 section 7); else null.
    destination = Column(String(32), nullable=True)
    read_at = Column(DateTime(timezone=True), nullable=True)
