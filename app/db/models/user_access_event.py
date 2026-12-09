"""History of admin changes to a user's access state (AML plan 4.1, Task 5a).

Append only: the service inserts, nothing updates or deletes. One row per change
(restrict, suspend, reactivate, close). ``note`` is internal and never shown to
the customer; ``reason_code`` is one of ``ACCESS_REASON_CODES``.
"""
import uuid

from sqlalchemy import Boolean, Column, DateTime, Enum, ForeignKey, Index, String, Text, func
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.models._enums import UserAccessState


class UserAccessEvent(Base):
    __tablename__ = "user_access_events"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    from_state = Column(
        Enum(UserAccessState, name="user_access_state_enum", create_type=False), nullable=False
    )
    to_state = Column(
        Enum(UserAccessState, name="user_access_state_enum", create_type=False), nullable=False
    )
    reason_code = Column(String(32), nullable=False)
    note = Column(Text, nullable=True)
    notify = Column(Boolean, nullable=False)
    notify_off_reason = Column(Text, nullable=True)
    actor_admin_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    approval_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_approvals.id", ondelete="RESTRICT"), nullable=True
    )
    # The case that justified it (cases arrive in Task 8; no FK until then).
    case_id = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (Index("ix_user_access_events_user_created", "user_id", "created_at"),)
