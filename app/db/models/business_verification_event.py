"""Every state change of a business (business plan 4.1). Append only.

One row per transition: from, to, who (the owner, an admin, Anchor or a job),
a reason code and an internal note. ``note`` is never shown to the customer.
Postgres refuses UPDATE, DELETE and TRUNCATE (``_append_only``).
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, String, Text, func
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.models._append_only import make_append_only
from app.db.models._enums import BusinessActorType, BusinessStatus, values_sql


class BusinessVerificationEvent(Base):
    __tablename__ = "business_verification_events"
    __table_args__ = (
        CheckConstraint(
            f"from_status IS NULL OR from_status IN ({values_sql(BusinessStatus)})",
            name="ck_business_verification_events_from",
        ),
        CheckConstraint(
            f"to_status IN ({values_sql(BusinessStatus)})",
            name="ck_business_verification_events_to",
        ),
        CheckConstraint(
            f"actor_type IN ({values_sql(BusinessActorType)})",
            name="ck_business_verification_events_actor",
        ),
        Index("ix_business_verification_events_business", "business_id", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    business_id = Column(
        UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    from_status = Column(String(32), nullable=True)  # NULL on creation
    to_status = Column(String(32), nullable=False)
    actor_type = Column(String(8), nullable=False)
    actor_user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    actor_admin_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    reason_code = Column(String(48), nullable=True)
    note = Column(Text, nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
    )


make_append_only(BusinessVerificationEvent.__table__)
