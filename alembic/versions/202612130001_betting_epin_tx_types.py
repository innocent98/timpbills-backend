"""add_betting_funding_and_epin_tx_types

Revision ID: 202612130001
Revises: 202612110001
Create Date: 2026-12-13 00:01:00.000000

"""
from alembic import op


# revision identifiers, used by Alembic.
revision = '202612130001'
down_revision = '202612110001'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ADD VALUE cannot run inside a transaction block on older Postgres,
    # so run it in autocommit. Both values land together so the ePIN PR needs
    # no migration of its own.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'betting_funding'")
        op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'epin'")


def downgrade() -> None:
    # Postgres cannot drop an enum value. Leaving the values in place is
    # harmless: nothing references them once the app code is rolled back.
    pass
