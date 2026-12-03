"""Anchor balance drift: a mismatch between Anchor's available balance and the
local wallet mirror, found by the reconciler.

A row is `suspect` on first sight (could be an in-flight webhook), `open` once
it persists across passes, then `acknowledged` by an admin or `cleared` when the
two sides agree again. At most one live (`suspect`/`open`) row per user.
"""

import uuid

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin
from app.db.models._enums import DriftStatus

__all__ = ["AnchorBalanceDrift", "DriftStatus"]

_LIVE = text("status IN ('suspect', 'open')")


class AnchorBalanceDrift(Base, TimestampMixin):
    __tablename__ = "anchor_balance_drifts"
    __table_args__ = (
        Index(
            "uq_drift_live_per_user",
            "user_id",
            unique=True,
            postgresql_where=_LIVE,
            sqlite_where=_LIVE,
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    anchor_account_id = Column(
        UUID(as_uuid=True),
        ForeignKey("anchor_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    status = Column(Enum(DriftStatus, name="drift_status_enum"), nullable=False)
    anchor_available_kobo = Column(BigInteger, nullable=True)
    mirror_kobo = Column(BigInteger, nullable=True)
    # Anchor minus mirror.
    diff_kobo = Column(BigInteger, nullable=True)
    first_seen_at = Column(DateTime(timezone=True), nullable=False)
    last_seen_at = Column(DateTime(timezone=True), nullable=False)
    passes = Column(Integer, nullable=False, default=1, server_default="1")
    acknowledged_by = Column(UUID(as_uuid=True), nullable=True)
    acknowledged_at = Column(DateTime(timezone=True), nullable=True)
    note = Column(Text, nullable=True)
