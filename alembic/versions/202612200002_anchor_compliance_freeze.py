"""anchor compliance freeze: anchor_accounts.compliance_frozen_at + error

AML plan Task 5b. ``compliance_frozen_at`` is set only when WE froze the
deposit account at Anchor because the user was suspended or closed; an
unfreeze is only ever sent for an account we froze (never one Anchor, the
dashboard or account deletion froze). ``compliance_freeze_error`` keeps the
last failed attempt (error type and status, never a response body).

Revision ID: 202612200002
Revises: 202612200001
Create Date: 2026-12-20 00:02:00.000000

"""

import sqlalchemy as sa

from alembic import op

revision = "202612200002"
down_revision = "202612200001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "anchor_accounts",
        sa.Column("compliance_frozen_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "anchor_accounts",
        sa.Column("compliance_freeze_error", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    bind = op.get_bind()
    held = bind.execute(
        sa.text("SELECT count(*) FROM anchor_accounts WHERE compliance_frozen_at IS NOT NULL")
    ).scalar()
    if held:
        # Dropping the column would forget which accounts we froze, so a later
        # reactivation could never unfreeze them. Reactivate (or unfreeze) first.
        raise RuntimeError(
            f"{held} Anchor account(s) are frozen for compliance; unfreeze them before downgrading."
        )
    op.drop_column("anchor_accounts", "compliance_freeze_error")
    op.drop_column("anchor_accounts", "compliance_frozen_at")
