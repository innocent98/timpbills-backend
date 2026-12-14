"""broadcast notifications: broadcasts, recipients, announcements preference

Revision ID: 202612270001
Revises: 202612260001
Create Date: 2026-12-14 16:00:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612270001"
down_revision = "202612260001"
branch_labels = None
depends_on = None


def _ts(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _admin(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(
        name,
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("admin_users.id", ondelete="RESTRICT"),
        nullable=nullable,
    )


def _fk(name: str, target: str, **kwargs) -> sa.Column:
    return sa.Column(
        name, postgresql.UUID(as_uuid=True), sa.ForeignKey(target, ondelete="CASCADE"), **kwargs
    )


def upgrade() -> None:
    op.add_column(
        "notification_preferences",
        sa.Column("announcements", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.add_column("notifications", sa.Column("destination", sa.String(32), nullable=True))
    op.create_table(
        "broadcasts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("type", sa.String(16), nullable=False),
        sa.Column("title", sa.String(65), nullable=False),
        sa.Column("body", sa.String(240), nullable=False),
        sa.Column("destination", sa.String(32), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        _ts("scheduled_at"),
        _admin("created_by", nullable=False),
        sa.Column(
            "approval_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("admin_approvals.id", ondelete="SET NULL"),
            nullable=True,
        ),
        _admin("approved_by"),
        _ts("approved_at"),
        _ts("test_sent_at"),
        _ts("started_at"),
        _ts("completed_at"),
        _ts("cancelled_at"),
        _admin("cancelled_by"),
        sa.Column("cancel_reason", sa.String(500), nullable=True),
        _ts("created_at", nullable=False),
        _ts("updated_at", nullable=False),
    )
    op.create_index("ix_broadcasts_status", "broadcasts", ["status"])
    op.create_table(
        "broadcast_recipients",
        _fk("broadcast_id", "broadcasts.id", primary_key=True),
        _fk("user_id", "users.id", primary_key=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        _ts("claimed_at"),
        sa.Column("attempts", sa.SmallInteger(), nullable=False, server_default="0"),
    )
    op.create_index(
        "ix_broadcast_recipients_status", "broadcast_recipients", ["broadcast_id", "status"]
    )
    op.create_index(
        "ix_broadcast_recipients_user_claimed", "broadcast_recipients", ["user_id", "claimed_at"]
    )


def downgrade() -> None:
    op.drop_table("broadcast_recipients")
    op.drop_table("broadcasts")
    op.drop_column("notifications", "destination")
    op.drop_column("notification_preferences", "announcements")
