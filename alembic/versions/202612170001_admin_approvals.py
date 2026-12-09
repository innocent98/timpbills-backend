"""admin approvals: two-person approval requests (maker-checker)

Revision ID: 202612170001
Revises: 202612160001
Create Date: 2026-12-17 00:01:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612170001"
down_revision = "202612160001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "admin_approvals",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("action_type", sa.String(64), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column(
            "requested_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("admin_users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "decided_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("admin_users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.Column("self_approved", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('pending','approved','rejected','expired','executed')",
            name="ck_admin_approvals_status",
        ),
    )
    op.create_index(
        "ix_admin_approvals_status_requested_at", "admin_approvals", ["status", "requested_at"]
    )
    op.create_index("ix_admin_approvals_requested_by", "admin_approvals", ["requested_by"])
    op.create_index(
        "uq_admin_approvals_pending_payload",
        "admin_approvals",
        ["action_type", "payload_hash"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("uq_admin_approvals_pending_payload", table_name="admin_approvals")
    op.drop_index("ix_admin_approvals_requested_by", table_name="admin_approvals")
    op.drop_index("ix_admin_approvals_status_requested_at", table_name="admin_approvals")
    op.drop_table("admin_approvals")
