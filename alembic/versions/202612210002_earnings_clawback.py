"""earnings: clawback state, and zero void markers for bills that earned nothing (C3)

Revision ID: 202612210002
Revises: 202612210001
Create Date: 2026-12-21 00:02:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612210002"
down_revision = "202612210001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("earnings", sa.Column("clawback_status", sa.String(16), nullable=True))
    op.add_column(
        "earnings",
        sa.Column(
            "clawback_tx_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        "ck_earnings_clawback_status",
        "earnings",
        "clawback_status is null or clawback_status in ('pending', 'done')",
    )
    op.drop_constraint("ck_earnings_amount_positive", "earnings", type_="check")
    op.create_check_constraint(
        "ck_earnings_amount", "earnings", "amount > 0 or (amount = 0 and status = 'void')"
    )
    op.create_index(
        "ix_earnings_clawback_pending",
        "earnings",
        ["clawback_status"],
        postgresql_where=sa.text("clawback_status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("ix_earnings_clawback_pending", table_name="earnings")
    op.execute("delete from earnings where amount = 0")
    op.drop_constraint("ck_earnings_amount", "earnings", type_="check")
    op.create_check_constraint("ck_earnings_amount_positive", "earnings", "amount > 0")
    op.drop_constraint("ck_earnings_clawback_status", "earnings", type_="check")
    op.drop_column("earnings", "clawback_tx_id")
    op.drop_column("earnings", "clawback_status")
