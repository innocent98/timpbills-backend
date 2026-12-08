"""One row per (user, notice kind, period) that scripts/send_anchor_notices.py
has sent. The unique constraint is the once-per-user guarantee: a rerun, a
second operator or a crash mid-batch can never send the same notice twice.

``period`` is the empty string for notices sent once ever, and ``YYYY-MM`` for
the monthly frozen balance reminder. It is NOT NULL so the unique constraint
holds on every database (NULLs never collide).
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import Column, DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base


class AnchorNoticeSend(Base):
    __tablename__ = "anchor_notice_sends"
    __table_args__ = (
        UniqueConstraint("user_id", "kind", "period", name="uq_anchor_notice_user_kind_period"),
        Index("ix_anchor_notice_kind_period", "kind", "period"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    kind = Column(String, nullable=False)
    period = Column(String, nullable=False, default="", server_default="")
    created_at = Column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
