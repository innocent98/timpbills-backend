"""admin_audit_log: append-only, hash-chained admin audit trail

AML plan Task 1 (CBN Baseline 5.9: tamper-proof audit trail). One row per admin
write, login, logout and failed login, written in the same transaction as the
action. A trigger blocks UPDATE, DELETE and TRUNCATE for every role.

Revision ID: 202612120001
Revises: 202612110001
Create Date: 2026-12-12 00:01:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612120001"
down_revision = "202612110001"
branch_labels = None
depends_on = None

GUARD_FUNCTION = """
CREATE OR REPLACE FUNCTION admin_audit_log_block_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION USING
        MESSAGE = 'admin_audit_log is append-only: ' || TG_OP || ' is not allowed',
        ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql;
"""


def upgrade() -> None:
    op.create_table(
        "admin_audit_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), primary_key=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor_admin_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("actor_email", sa.String(), nullable=True),
        sa.Column("actor_role", sa.String(length=32), nullable=True),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("target_type", sa.String(length=32), nullable=True),
        sa.Column("target_id", sa.String(length=64), nullable=True),
        sa.Column("before", postgresql.JSONB(), nullable=True),
        sa.Column("after", postgresql.JSONB(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("approval_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("ip_address", sa.String(length=45), nullable=True),
        sa.Column("user_agent", sa.String(length=256), nullable=True),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.Column("prev_hash", sa.String(length=64), nullable=False),
        sa.Column("row_hash", sa.String(length=64), nullable=False),
    )
    op.create_index("ix_admin_audit_log_occurred_at", "admin_audit_log", ["occurred_at"])
    op.create_index("ix_admin_audit_log_actor_admin_id", "admin_audit_log", ["actor_admin_id"])
    op.create_index("ix_admin_audit_log_target", "admin_audit_log", ["target_type", "target_id"])
    op.create_index("ix_admin_audit_log_action", "admin_audit_log", ["action"])

    op.execute(GUARD_FUNCTION)
    op.execute(
        "CREATE TRIGGER admin_audit_log_no_update_delete "
        "BEFORE UPDATE OR DELETE ON admin_audit_log "
        "FOR EACH ROW EXECUTE FUNCTION admin_audit_log_block_mutation()"
    )
    op.execute(
        "CREATE TRIGGER admin_audit_log_no_truncate "
        "BEFORE TRUNCATE ON admin_audit_log "
        "FOR EACH STATEMENT EXECUTE FUNCTION admin_audit_log_block_mutation()"
    )


def downgrade() -> None:
    # The audit trail must not be erased by a routine downgrade.
    count = op.get_bind().execute(sa.text("SELECT count(*) FROM admin_audit_log")).scalar()
    if count:
        raise RuntimeError(
            "refusing to drop admin_audit_log: it holds "
            f"{count} rows. Archive them first, then drop the table by hand."
        )
    # Dropping the table drops its triggers; then drop the shared function.
    op.drop_table("admin_audit_log")
    op.execute("DROP FUNCTION IF EXISTS admin_audit_log_block_mutation()")
