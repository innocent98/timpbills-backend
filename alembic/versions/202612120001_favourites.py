"""favourites: saved Timpbills people and bank accounts per user

Revision ID: 202612120001
Revises: 202612110002
Create Date: 2026-12-12 00:01:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612120001"
down_revision = "202612110002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    uuid_t = postgresql.UUID(as_uuid=True)
    op.create_table(
        "favourites",
        sa.Column("id", uuid_t, primary_key=True),
        sa.Column("user_id", uuid_t, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column(
            "counterparty_user_id",
            uuid_t,
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("account_number", sa.String(10), nullable=True),
        sa.Column("bank_code", sa.String(10), nullable=True),
        sa.Column("bank_name", sa.String(120), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('timpbills', 'bank')", name="ck_favourite_kind"),
        sa.CheckConstraint(
            "(kind = 'timpbills' AND counterparty_user_id IS NOT NULL AND bank_code IS NULL "
            "AND account_number IS NULL) OR "
            "(kind = 'bank' AND counterparty_user_id IS NULL AND bank_code IS NOT NULL "
            "AND account_number IS NOT NULL)",
            name="ck_favourite_shape",
        ),
    )
    op.create_index(
        "uq_favourite_user_person",
        "favourites",
        ["user_id", "counterparty_user_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'timpbills'"),
        sqlite_where=sa.text("kind = 'timpbills'"),
    )
    op.create_index(
        "uq_favourite_user_bank_account",
        "favourites",
        ["user_id", "bank_code", "account_number"],
        unique=True,
        postgresql_where=sa.text("kind = 'bank'"),
        sqlite_where=sa.text("kind = 'bank'"),
    )
    op.create_index("ix_favourite_user_created", "favourites", ["user_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_favourite_user_created", table_name="favourites")
    op.drop_index("uq_favourite_user_bank_account", table_name="favourites")
    op.drop_index("uq_favourite_user_person", table_name="favourites")
    op.drop_table("favourites")
