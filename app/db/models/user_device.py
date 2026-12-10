"""Which app installs a user signs in from (AML plan Task 6a, N14, rule R09).

One row per (user, device id). ``device_id`` is the random per-install id the
app sends in ``X-Device-Id``; it carries no personal data and is never used to
authenticate. Written at most once an hour per pair from ``get_current_user``.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base


class UserDevice(Base):
    __tablename__ = "user_devices"
    __table_args__ = (
        UniqueConstraint("user_id", "device_id", name="uq_user_devices_user_device"),
        Index("ix_user_devices_device_last_seen", "device_id", "last_seen_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    device_id = Column(String(64), nullable=False)
    first_seen_at = Column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    last_seen_at = Column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    last_ip = Column(String(45), nullable=True)
    app_build = Column(Integer, nullable=True)
    app_platform = Column(String(16), nullable=True)
