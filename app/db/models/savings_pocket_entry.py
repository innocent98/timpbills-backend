"""Append only ledger of every change to a pocket's balance (plan 4.2).

One row per deposit, withdrawal, close or shortfall, with the pocket balance
after it, so the nightly check can prove each pocket equals the sum of its
entries. On Postgres a trigger refuses UPDATE and DELETE for every role, as
``admin_audit_log`` does. TRUNCATE is not blocked: the rows reference
``users``, so the test harness's ``TRUNCATE ... CASCADE`` reaches this table,
and truncating is an operator act, never an app path. The trigger SQL lives
here so the test metadata and the Alembic migration (which keeps its own
frozen copy) agree.

``idempotency_key`` is unique per user: the app's ``Idempotency-Key`` for a
deposit or withdrawal, so a retried request finds the first entry instead of
moving money twice.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    DDL,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    event,
)
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.models._enums import PocketEntryKind

_KINDS = ", ".join(f"'{k.value}'" for k in PocketEntryKind)

POCKET_ENTRY_GUARD_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION savings_pocket_entries_block_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION USING
        MESSAGE = 'savings_pocket_entries is append-only: ' || TG_OP || ' is not allowed',
        ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql;
"""

POCKET_ENTRY_ROW_TRIGGER_SQL = """
CREATE TRIGGER savings_pocket_entries_no_update_delete
BEFORE UPDATE OR DELETE ON savings_pocket_entries
FOR EACH ROW EXECUTE FUNCTION savings_pocket_entries_block_mutation();
"""


class SavingsPocketEntry(Base):
    __tablename__ = "savings_pocket_entries"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_pocket_entries_amount_positive"),
        CheckConstraint(
            "pocket_balance_after >= 0", name="ck_pocket_entries_balance_after_non_negative"
        ),
        CheckConstraint(f"kind IN ({_KINDS})", name="ck_pocket_entries_kind"),
        UniqueConstraint("user_id", "idempotency_key", name="uq_pocket_entries_user_key"),
        Index("ix_pocket_entries_pocket_created", "pocket_id", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    pocket_id = Column(
        UUID(as_uuid=True),
        ForeignKey("savings_pockets.id", ondelete="RESTRICT"),
        nullable=False,
    )
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    kind = Column(String(12), nullable=False)
    amount = Column(Numeric(14, 2), nullable=False)
    pocket_balance_after = Column(Numeric(14, 2), nullable=False)
    transaction_id = Column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=True
    )
    idempotency_key = Column(String(128), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))


# Postgres only: create the append only triggers whenever the table is created
# from metadata (the tests/pg schema). SQLite has no trigger parity.
for _ddl in (POCKET_ENTRY_GUARD_FUNCTION_SQL, POCKET_ENTRY_ROW_TRIGGER_SQL):
    event.listen(
        SavingsPocketEntry.__table__,
        "after_create",
        DDL(_ddl).execute_if(dialect="postgresql"),
    )
