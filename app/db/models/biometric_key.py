"""Device-bound biometric public key (Phase 2 auth). One row per user:
enrolling a new device replaces the row (spec D5)."""
import uuid
from datetime import UTC, datetime

from sqlalchemy import Column, DateTime, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin


class BiometricKey(Base, TimestampMixin):
    __tablename__ = "biometric_keys"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    device_id = Column(String(64), nullable=False)
    public_key = Column(Text, nullable=False)
    platform = Column(String(16), nullable=False)
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    # Public handle for passwordless login. Regenerated on every enrol so an
    # old key_id dies with the old key. Never log it together with device_id.
    key_id = Column(
        UUID(as_uuid=True), nullable=False, unique=True, index=True, default=uuid.uuid4
    )
    enrolled_at = Column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    last_login_at = Column(DateTime(timezone=True), nullable=True)
