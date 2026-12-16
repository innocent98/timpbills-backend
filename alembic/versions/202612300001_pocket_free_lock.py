"""savings pockets: target date and the optional free lock

Free lock (approved 2026-12-15): a pocket may carry a display only target date
and, separately, an opt in lock until a date. While locked the server refuses
to move money back or delete a pocket that holds money. Breaking a lock costs
nothing but a 48 hour cooling period. No fee, no penalty, no money touched.

Four nullable columns on ``savings_pockets``; no backfill (every existing
pocket is unlocked) and no data rewrite, so the downgrade is a plain drop.

Revision ID: 202612300001
Revises: 202612290001
Create Date: 2026-12-30 00:01:00.000000

"""

import sqlalchemy as sa

from alembic import op

revision = "202612300001"
down_revision = "202612290001"
branch_labels = None
depends_on = None

_CHECK = "ck_savings_pockets_lock_break"


def upgrade() -> None:
    op.add_column("savings_pockets", sa.Column("target_date", sa.Date(), nullable=True))
    op.add_column("savings_pockets", sa.Column("lock_until", sa.Date(), nullable=True))
    op.add_column(
        "savings_pockets",
        sa.Column("lock_break_requested_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "savings_pockets",
        sa.Column("lock_break_effective_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        _CHECK,
        "savings_pockets",
        "(lock_break_requested_at IS NULL AND lock_break_effective_at IS NULL) OR "
        "(lock_until IS NOT NULL AND lock_break_requested_at IS NOT NULL "
        "AND lock_break_effective_at IS NOT NULL "
        "AND lock_break_effective_at >= lock_break_requested_at)",
    )


def downgrade() -> None:
    # Dropping the columns lifts every lock: the money was always the customer's
    # and stays in the account, so nothing is stranded or lost.
    op.drop_constraint(_CHECK, "savings_pockets", type_="check")
    op.drop_column("savings_pockets", "lock_break_effective_at")
    op.drop_column("savings_pockets", "lock_break_requested_at")
    op.drop_column("savings_pockets", "lock_until")
    op.drop_column("savings_pockets", "target_date")
