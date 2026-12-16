"""business accounts: claim marker for opening the Anchor CURRENT account (Task B7)

Revision ID: 202612250005
Revises: 202612250004
Create Date: 2026-12-11
"""

import sqlalchemy as sa

from alembic import op

revision = "202612250005"
down_revision = "202612250004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Set (and committed) before asking Anchor for the account, so two workers
    # never open two accounts and no row lock is held across the Anchor call.
    op.add_column(
        "businesses",
        sa.Column("account_open_started_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("businesses", "account_open_started_at")
