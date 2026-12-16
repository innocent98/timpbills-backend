"""business KYB: officer owner entry id, KYB check and send markers (Task B4)

Revision ID: 202612250003
Revises: 202612250002
Create Date: 2026-12-10
"""

import sqlalchemy as sa

from alembic import op

revision = "202612250003"
down_revision = "202612250002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "business_officers",
        sa.Column("anchor_owner_officer_id", sa.String(length=64), nullable=True),
    )
    for name, column_type in (
        ("kyb_checked_at", sa.DateTime(timezone=True)),
        ("kyb_last_status", sa.String(length=32)),
        ("kyb_send_started_at", sa.DateTime(timezone=True)),
        ("anchor_create_attempted_at", sa.DateTime(timezone=True)),
    ):
        op.add_column("businesses", sa.Column(name, column_type, nullable=True))
    # The sweeper reads businesses in KYB by the oldest check first.
    op.create_index(
        "ix_businesses_kyb_sweep",
        "businesses",
        ["kyb_checked_at"],
        postgresql_where=sa.text(
            "status IN ('kyb_submitted', 'awaiting_documents', 'kyb_manual_review')"
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_businesses_kyb_sweep", table_name="businesses")
    for name in (
        "anchor_create_attempted_at",
        "kyb_send_started_at",
        "kyb_last_status",
        "kyb_checked_at",
    ):
        op.drop_column("businesses", name)
    op.drop_column("business_officers", "anchor_owner_officer_id")
