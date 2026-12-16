"""add_gift_card_tx_type

Revision ID: 202611270100
Revises: 202610310100
Create Date: 2026-11-27 01:00:00.000000

"""
from alembic import op


# revision identifiers, used by Alembic.
revision = '202611270100'
down_revision = '202610310100'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ADD VALUE cannot run inside a transaction block on older Postgres,
    # so run it in autocommit.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'gift_card'")


def downgrade() -> None:
    # Postgres cannot drop an enum value. Leaving the value in place is
    # harmless: nothing references it once the app code is rolled back.
    pass
