"""business review: neutral reasons shown to the customer (Task B5)

Revision ID: 202612250004
Revises: 202612250003
Create Date: 2026-12-10
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612250004"
down_revision = "202612250003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Codes from a fixed neutral list (no screening or AML words), set when
    # compliance or Anchor asks for changes and cleared on resubmit.
    op.add_column(
        "businesses",
        sa.Column(
            "review_reason_codes",
            sa.JSON().with_variant(postgresql.JSONB(), "postgresql"),
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
    )


def downgrade() -> None:
    op.drop_column("businesses", "review_reason_codes")
