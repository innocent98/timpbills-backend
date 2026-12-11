"""Internal watch list (AML plan 4.7, Task 10).

``watchlist_entries``: names, bank accounts, phones or Timpbills users that
compliance wants stopped. Adding or removing an entry goes through a second
person's approval. Account numbers and phones are never stored: only a keyed
hash (``value_key``) and a masked form (``display``). Names are stored
normalised (lower case, accents and punctuation dropped, words sorted) so
"OKAFOR, John" and "john okafor" are the same entry.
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

WATCHLIST_KINDS = ("name", "account", "phone", "user")
WATCHLIST_LIST_TYPES = ("internal", "sanctions", "pep", "law_enforcement")


def _now() -> datetime:
    return datetime.now(UTC)


class WatchlistEntry(Base):
    __tablename__ = "watchlist_entries"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('name', 'account', 'phone', 'user')", name="ck_watchlist_entries_kind"
        ),
        CheckConstraint(
            "list_type IN ('internal', 'sanctions', 'pep', 'law_enforcement')",
            name="ck_watchlist_entries_list_type",
        ),
        # One live entry per value; a removed one may be added again later.
        Index(
            "uq_watchlist_entries_live_value",
            "kind",
            "value_key",
            unique=True,
            postgresql_where=text("removed_at IS NULL"),
            sqlite_where=text("removed_at IS NULL"),
        ),
        Index("ix_watchlist_entries_value", "value_key"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    kind = Column(String(16), nullable=False)
    value_key = Column(String(128), nullable=False)
    display = Column(String(160), nullable=False)
    # Groups the variants of one person or company ("Person A, sanctions list").
    subject = Column(String(160), nullable=True)
    list_type = Column(String(16), nullable=False)
    note = Column(Text, nullable=False)
    added_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=False
    )
    approval_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_approvals.id", ondelete="RESTRICT"), nullable=True
    )
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    removed_at = Column(DateTime(timezone=True), nullable=True)
    removed_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    removal_approval_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_approvals.id", ondelete="RESTRICT"), nullable=True
    )
    removal_reason = Column(Text, nullable=True)
