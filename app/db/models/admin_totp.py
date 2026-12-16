import uuid

from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin


class AdminTotp(TimestampMixin, Base):
    """One TOTP secret per admin. The secret is Fernet-encrypted; ``confirmed_at``
    stays null until the admin proves a first code. ``last_used_step`` is the
    30-second step of the last accepted code (replay protection)."""

    __tablename__ = "admin_totp"

    admin_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="CASCADE"), primary_key=True
    )
    secret_enc = Column(Text, nullable=False)
    confirmed_at = Column(DateTime(timezone=True), nullable=True)
    last_used_step = Column(BigInteger, nullable=True)
    failed_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    locked_until = Column(DateTime(timezone=True), nullable=True)


class AdminRecoveryCode(TimestampMixin, Base):
    """Single-use recovery code, stored only as a keyed hash."""

    __tablename__ = "admin_recovery_codes"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    admin_id = Column(
        UUID(as_uuid=True),
        ForeignKey("admin_users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    code_hash = Column(String(64), nullable=False)
    used_at = Column(DateTime(timezone=True), nullable=True)
