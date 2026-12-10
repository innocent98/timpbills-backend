"""Internal admin notes (AML plan Task 6b, section 4.2).

Append only: there is no edit or delete path. A note is attached to a user, a
transaction, a transfer report or (from Task 8) a case, by type and id. Notes
are internal and never shown to the customer.
"""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base

NOTE_TARGET_TYPES = ("user", "transaction", "report", "case")


def _now() -> datetime:
    return datetime.now(UTC)


class AdminNote(Base):
    __tablename__ = "admin_notes"
    __table_args__ = (
        CheckConstraint(
            "target_type IN ('user', 'transaction', 'report', 'case')",
            name="ck_admin_notes_target_type",
        ),
        Index("ix_admin_notes_target_created", "target_type", "target_id", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    target_type = Column(String(16), nullable=False)
    target_id = Column(String(64), nullable=False)
    author_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=False
    )
    body = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)
