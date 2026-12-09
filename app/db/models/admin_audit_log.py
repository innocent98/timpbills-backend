"""Append-only, hash-chained admin audit log (AML plan, Task 1, Baseline 5.9).

Every admin write, login, logout and failed login lands here in the SAME
database transaction as the action it describes (see
``AdminAuditService.record``). Each row carries ``prev_hash`` (the previous
row's ``row_hash``) and its own ``row_hash``, so deleting or editing any row
breaks the chain and ``verify_chain`` reports the first break.

On Postgres a trigger rejects UPDATE, DELETE and TRUNCATE for every role,
including the application role. The trigger SQL lives here so the test
metadata (``Base.metadata.create_all`` on a throwaway schema) and the Alembic
migration (which carries its own copy, migrations must stay frozen) agree.

The actor is stored as a plain UUID plus an email/role snapshot, with no
foreign key: the log must outlive the admin row it describes.
"""
from datetime import UTC, datetime

from sqlalchemy import (
    DDL,
    JSON,
    BigInteger,
    Column,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    event,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.db.base import Base

# SQLite (unit tests) only autoincrements INTEGER primary keys.
_PK_TYPE = BigInteger().with_variant(Integer(), "sqlite")

AUDIT_GUARD_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION admin_audit_log_block_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION USING
        MESSAGE = 'admin_audit_log is append-only: ' || TG_OP || ' is not allowed',
        ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql;
"""

AUDIT_ROW_TRIGGER_SQL = """
CREATE TRIGGER admin_audit_log_no_update_delete
BEFORE UPDATE OR DELETE ON admin_audit_log
FOR EACH ROW EXECUTE FUNCTION admin_audit_log_block_mutation();
"""

AUDIT_TRUNCATE_TRIGGER_SQL = """
CREATE TRIGGER admin_audit_log_no_truncate
BEFORE TRUNCATE ON admin_audit_log
FOR EACH STATEMENT EXECUTE FUNCTION admin_audit_log_block_mutation();
"""


class AdminAuditLog(Base):
    __tablename__ = "admin_audit_log"

    id = Column(_PK_TYPE, primary_key=True, autoincrement=True)
    occurred_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    # Who. No FK on purpose (the log outlives admin rows); NULL for a failed
    # login by an unknown email or a system action.
    actor_admin_id = Column(UUID(as_uuid=True), nullable=True)
    actor_email = Column(String, nullable=True)
    actor_role = Column(String(32), nullable=True)
    # What and on what, e.g. ``user.update`` on target ``user`` / ``<uuid>``.
    action = Column(String(64), nullable=False)
    target_type = Column(String(32), nullable=True)
    target_id = Column(String(64), nullable=True)
    before = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    after = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    reason = Column(Text, nullable=True)
    # Filled by the approvals feature (Task 4); nullable until then.
    approval_id = Column(UUID(as_uuid=True), nullable=True)
    ip_address = Column(String(45), nullable=True)
    user_agent = Column(String(256), nullable=True)
    request_id = Column(String(64), nullable=True)
    prev_hash = Column(String(64), nullable=False)
    row_hash = Column(String(64), nullable=False)

    __table_args__ = (
        Index("ix_admin_audit_log_occurred_at", "occurred_at"),
        Index("ix_admin_audit_log_actor_admin_id", "actor_admin_id"),
        Index("ix_admin_audit_log_target", "target_type", "target_id"),
        Index("ix_admin_audit_log_action", "action"),
    )


# Postgres only: create the append-only triggers whenever the table is
# created from metadata (test schema). SQLite has no trigger parity; the
# hash chain is what the unit tests rely on there.
for _ddl in (AUDIT_GUARD_FUNCTION_SQL, AUDIT_ROW_TRIGGER_SQL, AUDIT_TRUNCATE_TRIGGER_SQL):
    event.listen(
        AdminAuditLog.__table__,
        "after_create",
        DDL(_ddl).execute_if(dialect="postgresql"),
    )
