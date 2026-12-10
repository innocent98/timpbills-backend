"""The customer's own protections (N18): Night Shield and Large amount check
settings, the face checks that answer a step-up, and ``security_events``.

``user_security_settings`` holds what is in force now plus one pending
weakening change (turning a protection off, raising an amount, narrowing the
night window) that takes effect 12 hours after it was asked for. No row means
the defaults: both protections off.

``step_up_attempts`` records every Dojah result the backend judged, keyed by
the Dojah reference (unique: a result is judged once, so it can never verify a
second challenge). Failures feed the lockout (5 in 15 minutes lock step-up for
30 minutes).

``security_events`` is the durable signal table the AML plan's Task 7 rules
R08 (repeated failed face checks) and R15 (protection switched off, then a big
transfer) read. N18 creates it and writes protection changes and face check
failures; Task 7 adds PIN lockouts and new devices to the same table.
"""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Time,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.db.base import Base

_JSON = JSON().with_variant(JSONB(), "postgresql")


def _now() -> datetime:
    return datetime.now(UTC)


class UserSecuritySettings(Base):
    __tablename__ = "user_security_settings"
    __table_args__ = (
        CheckConstraint("night_amount > 0", name="ck_user_security_settings_night_amount"),
        CheckConstraint("large_amount > 0", name="ck_user_security_settings_large_amount"),
    )

    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    night_shield_enabled = Column(Boolean, nullable=False, default=False)
    # Lagos wall-clock times; the window is [night_start, night_end), wrapping
    # midnight when start > end.
    night_start = Column(Time, nullable=False)
    night_end = Column(Time, nullable=False)
    night_amount = Column(Numeric(14, 2), nullable=False)
    large_amount_enabled = Column(Boolean, nullable=False, default=False)
    large_amount = Column(Numeric(14, 2), nullable=False)
    # {field: new value as JSON text} for weakening changes not yet in force.
    pending_change = Column(_JSON, nullable=True)
    pending_effective_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=_now)


class StepUpAttempt(Base):
    __tablename__ = "step_up_attempts"
    __table_args__ = (
        CheckConstraint("outcome IN ('passed', 'failed')", name="ck_step_up_attempts_outcome"),
        Index("ix_step_up_attempts_user_created", "user_id", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    grant_id = Column(
        UUID(as_uuid=True), ForeignKey("step_up_grants.id", ondelete="SET NULL"), nullable=True
    )
    # The reference the app sent. Unique: one Dojah result is judged once.
    provider_reference = Column(String(64), nullable=False, unique=True)
    outcome = Column(String(8), nullable=False)
    failure_reason = Column(String(32), nullable=True)
    liveness_passed = Column(Boolean, nullable=True)
    match_score = Column(Numeric(5, 2), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)


class SecurityEvent(Base):
    __tablename__ = "security_events"
    __table_args__ = (
        Index("ix_security_events_user_created", "user_id", "created_at"),
        Index("ix_security_events_kind_created", "kind", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # protection_changed | step_up_failed | step_up_locked (N18); Task 7 adds
    # pin_locked and new_device.
    kind = Column(String(32), nullable=False)
    detail = Column(_JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)
