"""AML alerts (AML plan 4.3).

Task 10 (screening) needs somewhere to raise rule R13, and Task 8 (cases)
links alerts to cases, but the monitoring engine (Task 7) is not built yet. So
this table carries the plan's alert columns now and Task 7 adds the engine,
the rule rows and the alert endpoints on top of it without changing it.

``dedupe_key`` is unique: one alert per rule, user and window (the rule builds
the key), so a busy user never floods the queue. Alerts are internal and are
never shown to the customer (tipping off).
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
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.db.base import Base

_JSON = JSON().with_variant(JSONB(), "postgresql")

ALERT_SEVERITIES = ("low", "medium", "high")
ALERT_STATUSES = ("new", "in_review", "closed_false_positive", "closed_no_action", "escalated")
ALERT_OPEN_STATUSES = ("new", "in_review")


def _now() -> datetime:
    return datetime.now(UTC)


class AmlAlert(Base):
    __tablename__ = "aml_alerts"
    __table_args__ = (
        CheckConstraint("severity IN ('low', 'medium', 'high')", name="ck_aml_alerts_severity"),
        CheckConstraint(
            "status IN ('new', 'in_review', 'closed_false_positive', 'closed_no_action', "
            "'escalated')",
            name="ck_aml_alerts_status",
        ),
        Index("ix_aml_alerts_status_created", "status", "created_at"),
        Index("ix_aml_alerts_user_created", "user_id", "created_at"),
        Index("ix_aml_alerts_rule_created", "rule_code", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    rule_code = Column(String(16), nullable=False)
    # Null for a system health alert (no customer behind it).
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=True)
    severity = Column(String(8), nullable=False)
    status = Column(String(24), nullable=False, default="new", server_default="new")
    shadow = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    # References, sums and the window; ids and amounts only, never contact data.
    context = Column(_JSON, nullable=False, default=dict, server_default=text("'{}'"))
    dedupe_key = Column(String(160), nullable=False, unique=True)
    assigned_to = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    due_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    closed_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    closing_note = Column(Text, nullable=True)
