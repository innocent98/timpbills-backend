"""virtual cards: terminate bookkeeping on cards

Virtual cards plan Task C6 (section 4.3 path 5). Two nullable columns on
``cards``: ``terminate_requested_at`` (the 30 day retry window for money still
on a closing card starts here) and ``terminate_reason``. No data change.

Revision ID: 202612230002
Revises: 202612230001
Create Date: 2026-12-23 00:02:00.000000

"""

import sqlalchemy as sa

from alembic import op

revision = "202612230002"
down_revision = "202612230001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "cards", sa.Column("terminate_requested_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("cards", sa.Column("terminate_reason", sa.String(length=40), nullable=True))


def downgrade() -> None:
    op.drop_column("cards", "terminate_reason")
    op.drop_column("cards", "terminate_requested_at")
