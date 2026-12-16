"""Every change of a business's risk rating (business plan 4.7, B12). Append only.

``approval_id`` is set when lowering a high rating went through a second
person. Postgres refuses UPDATE, DELETE and TRUNCATE (``_append_only``).
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.db.base import Base
from app.db.models._append_only import make_append_only
from app.db.models._enums import BusinessActorType, BusinessRiskRating, values_sql

_JSON = JSON().with_variant(JSONB(), "postgresql")


class BusinessRiskRatingEvent(Base):
    __tablename__ = "business_risk_rating_events"
    __table_args__ = (
        CheckConstraint(
            f"from_rating IS NULL OR from_rating IN ({values_sql(BusinessRiskRating)})",
            name="ck_business_risk_rating_events_from",
        ),
        CheckConstraint(
            f"to_rating IN ({values_sql(BusinessRiskRating)})",
            name="ck_business_risk_rating_events_to",
        ),
        CheckConstraint(
            f"actor_type IN ({values_sql(BusinessActorType)})",
            name="ck_business_risk_rating_events_actor",
        ),
        Index("ix_business_risk_rating_events_business", "business_id", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    business_id = Column(
        UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    from_rating = Column(String(8), nullable=True)
    to_rating = Column(String(8), nullable=False)
    reasons = Column(_JSON, nullable=False, default=list, server_default=text("'[]'"))
    actor_type = Column(String(8), nullable=False)
    actor_admin_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    approval_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_approvals.id", ondelete="RESTRICT"), nullable=True
    )
    note = Column(Text, nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
    )


make_append_only(BusinessRiskRatingEvent.__table__)
