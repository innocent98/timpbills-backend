"""add_education_intl_airtime_tx_types

Revision ID: 202610310100
Revises: 202610130100
Create Date: 2026-10-31 01:00:00.000000

"""
from alembic import op


# revision identifiers, used by Alembic.
revision = '202610310100'
down_revision = '202610130100'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ADD VALUE cannot run inside a transaction block on older Postgres,
    # so run it in autocommit.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'education'")
        op.execute(
            "ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'international_airtime'"
        )


def downgrade() -> None:
    # Postgres cannot drop an enum value. Leaving the values in place is
    # harmless: nothing references them once the app code is rolled back.
    pass
