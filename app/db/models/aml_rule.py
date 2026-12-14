"""AML monitoring rules (AML plan 4.3, Task 7).

One row per rule the engine evaluates. The thresholds in ``params`` are data:
compliance edits them through the admin console, a second admin approves (N8),
and ``version`` moves on every change so an approval asked against an older
version is refused. The code in ``app/services/aml/rules`` holds only what each
rule computes, the seeded defaults and the validators.
"""

from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.db.base import Base

_JSON = JSON().with_variant(JSONB(), "postgresql")

RULE_ACTIONS = ("alert", "hold")


class AmlRule(Base):
    __tablename__ = "aml_rules"
    __table_args__ = (
        CheckConstraint("severity IN ('low', 'medium', 'high')", name="ck_aml_rules_severity"),
        CheckConstraint("action IN ('alert', 'hold')", name="ck_aml_rules_action"),
    )

    code = Column(String(16), primary_key=True)
    name = Column(String(120), nullable=False)
    description = Column(String(500), nullable=False)
    enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    severity = Column(String(8), nullable=False)
    action = Column(String(8), nullable=False, default="alert", server_default="alert")
    params = Column(_JSON, nullable=False, default=dict, server_default=text("'{}'"))
    version = Column(Integer, nullable=False, default=1, server_default=text("1"))
    updated_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    updated_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))
