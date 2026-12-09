"""transactions.category: spending category chosen on a transfer

Nullable, no default: adding it rewrites nothing. Only transfers carry one; bills
are categorised by type when read.

Revision ID: 202612140002
Revises: 202612130001
Create Date: 2026-12-14 00:02:00.000000

"""

import sqlalchemy as sa

from alembic import op

revision = "202612140002"
down_revision = "202612130001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("transactions", sa.Column("category", sa.String(length=16), nullable=True))


def downgrade() -> None:
    op.drop_column("transactions", "category")
