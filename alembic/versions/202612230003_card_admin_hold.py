"""virtual cards: admin compliance hold and admin unfund on cards

Virtual cards plan Task C8. Four nullable columns on ``cards``:

- ``admin_hold_at``, ``admin_hold_reason``, ``admin_hold_by``: a compliance
  freeze placed on the card by an admin (``POST /admin/cards/{id}/compliance-freeze``).
  The compliance converge holds the card while this is set OR the user's access
  state stops money out, so the daily reconcile never lifts an admin's hold.
- ``admin_unfund_at``: an approved admin move of the card's money back to the
  balance that has not run yet (the worker clears it).

No data change.

Revision ID: 202612230003
Revises: 202612230002
Create Date: 2026-12-23 00:03:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612230003"
down_revision = "202612230002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("cards", sa.Column("admin_hold_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("cards", sa.Column("admin_hold_reason", sa.String(length=500), nullable=True))
    op.add_column(
        "cards",
        sa.Column(
            "admin_hold_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("admin_users.id", name="fk_cards_admin_hold_by", ondelete="RESTRICT"),
            nullable=True,
        ),
    )
    op.add_column("cards", sa.Column("admin_unfund_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("cards", "admin_unfund_at")
    op.drop_column("cards", "admin_hold_by")
    op.drop_column("cards", "admin_hold_reason")
    op.drop_column("cards", "admin_hold_at")
