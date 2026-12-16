"""savings pockets: lock ready push marker and break cooldown

Pocket gaps (2026-12-15). Two nullable columns on ``savings_pockets``:

* ``lock_ready_notified_at``: set once when the sweep claims the "your money is
  ready" push for a lock (a finished break, or the lock day), so the push goes
  out once. Cleared when the pocket is locked again.
* ``lock_break_next_at``: set when a break is cancelled, to 24 hours after that
  break was asked. A new break cannot be asked before it (no break, cancel,
  break loop).

No backfill and no data rewrite, so the downgrade is a plain drop.

Revision ID: 202612310001
Revises: 202612300001
Create Date: 2026-12-31 00:01:00.000000

"""

import sqlalchemy as sa

from alembic import op

revision = "202612310001"
down_revision = "202612300001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "savings_pockets",
        sa.Column("lock_ready_notified_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "savings_pockets",
        sa.Column("lock_break_next_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("savings_pockets", "lock_break_next_at")
    op.drop_column("savings_pockets", "lock_ready_notified_at")
