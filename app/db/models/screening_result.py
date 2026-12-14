"""Screening evidence (AML plan 4.7, Task 10).

One row per screening check (onboarding, a payment the watch list stopped, a
business officer): the evidence the CBN Baseline 5.3(a)(iv) asks for. A
``match`` starts ``open``; compliance resolves it as a ``false_positive``
(payments flow again) or ``confirmed``. Matches carry masked values only.
"""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import (
    JSON,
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

SCREENING_SUBJECT_TYPES = ("user", "counterparty", "business_officer", "business")
SCREENING_CONTEXTS = ("onboarding", "payment", "manual", "business")
SCREENING_OUTCOMES = ("clear", "match", "error")
SCREENING_RESOLUTIONS = ("open", "false_positive", "confirmed")


def _now() -> datetime:
    return datetime.now(UTC)


class ScreeningResult(Base):
    __tablename__ = "screening_results"
    __table_args__ = (
        CheckConstraint(
            "subject_type IN ('user', 'counterparty', 'business_officer', 'business')",
            name="ck_screening_results_subject_type",
        ),
        CheckConstraint(
            "context IN ('onboarding', 'payment', 'manual', 'business')",
            name="ck_screening_results_context",
        ),
        CheckConstraint(
            "outcome IN ('clear', 'match', 'error')", name="ck_screening_results_outcome"
        ),
        CheckConstraint(
            "resolution IS NULL OR resolution IN ('open', 'false_positive', 'confirmed')",
            name="ck_screening_results_resolution",
        ),
        Index("ix_screening_results_user_checked", "user_id", "checked_at"),
        Index("ix_screening_results_subject", "subject_type", "subject_id"),
        Index("ix_screening_results_resolution", "resolution", "checked_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    subject_type = Column(String(24), nullable=False)
    subject_id = Column(String(64), nullable=False)
    # The customer whose activity the check belongs to (null for a business
    # officer screened before the business has a user behind it).
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=True)
    context = Column(String(16), nullable=False)
    provider = Column(String(32), nullable=False)
    outcome = Column(String(8), nullable=False)
    # [{source, list_type, kind, entry_id, display, score}]; masked values only.
    matches = Column(_JSON, nullable=False, default=list, server_default=text("'[]'"))
    alert_id = Column(
        UUID(as_uuid=True), ForeignKey("aml_alerts.id", ondelete="RESTRICT"), nullable=True
    )
    transaction_hold_id = Column(
        UUID(as_uuid=True), ForeignKey("transaction_holds.id", ondelete="RESTRICT"), nullable=True
    )
    checked_at = Column(DateTime(timezone=True), nullable=False, default=_now)
    checked_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    resolution = Column(String(16), nullable=True)
    resolved_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    resolution_note = Column(Text, nullable=True)
