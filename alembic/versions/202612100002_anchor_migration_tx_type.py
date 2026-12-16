"""anchor wallet migration: internal transaction type

The move of a Paystack-era balance to Anchor is a book transfer outbox row, and
every outbox row hangs off a transaction. That transaction is an internal
record (hidden from the customer's history); this adds its type.

Revision ID: 202612100002
Revises: 202612100001
Create Date: 2026-12-10 00:02:00.000000

"""

from alembic import op

revision = "202612100002"
down_revision = "202612100001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        # ADD VALUE cannot run inside a transaction block on older Postgres,
        # so run it in autocommit.
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'migration'")


def downgrade() -> None:
    # Postgres cannot drop an enum value: 'migration' stays on tx_type_enum.
    # Unused values are harmless once the app code is rolled back.
    pass
