"""savings pockets: savings_pockets, savings_pocket_entries, wallets.pockets_total,
two transaction types

Savings pockets plan 4.2 (option A: earmarks in our database, nothing at
Anchor). ``wallets.pockets_total`` is the part of ``balance`` set aside in
open pockets; ``balance`` keeps meaning the whole Anchor account. Entries are
append only (a trigger refuses UPDATE and DELETE).

The two ``tx_type_enum`` values cannot be removed on downgrade (Postgres
cannot drop an enum value); leaving them is harmless once the code is rolled
back. A downgrade refuses while any pocket holds money, so no one's savings
silently become spendable or vanish from history: empty and close every
pocket first (plan 9).

Revision ID: 202612220001
Revises: 202612200004
Create Date: 2026-12-22 00:01:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612220001"
down_revision = "202612200004"
branch_labels = None
depends_on = None

_UUID = postgresql.UUID(as_uuid=True)

# Frozen copies (migrations must not import app code that may change).
_GUARD_FUNCTION = """
CREATE OR REPLACE FUNCTION savings_pocket_entries_block_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION USING
        MESSAGE = 'savings_pocket_entries is append-only: ' || TG_OP || ' is not allowed',
        ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql;
"""

_ROW_TRIGGER = """
CREATE TRIGGER savings_pocket_entries_no_update_delete
BEFORE UPDATE OR DELETE ON savings_pocket_entries
FOR EACH ROW EXECUTE FUNCTION savings_pocket_entries_block_mutation();
"""


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'pocket_deposit'")
        op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'pocket_withdrawal'")

    op.add_column(
        "wallets",
        sa.Column("pockets_total", sa.Numeric(14, 2), nullable=False, server_default="0"),
    )
    op.create_check_constraint(
        "wallet_pockets_total_non_negative", "wallets", "pockets_total >= 0"
    )

    op.create_table(
        "savings_pockets",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column(
            "user_id", _UUID, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
        ),
        sa.Column("name", sa.String(length=30), nullable=False),
        sa.Column("target_amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("colour", sa.String(length=8), nullable=False),
        sa.Column("balance", sa.Numeric(14, 2), nullable=False, server_default="0"),
        sa.Column("status", sa.String(length=8), nullable=False, server_default="open"),
        sa.Column("goal_reached_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("balance >= 0", name="ck_savings_pockets_balance_non_negative"),
        sa.CheckConstraint(
            "target_amount > 0 AND target_amount <= 100000000.00",
            name="ck_savings_pockets_target_range",
        ),
        sa.CheckConstraint(
            "length(name) >= 2 AND length(name) <= 30", name="ck_savings_pockets_name_length"
        ),
        sa.CheckConstraint(
            "colour IN ('violet', 'green', 'amber', 'pink', 'ink')",
            name="ck_savings_pockets_colour",
        ),
        sa.CheckConstraint("status IN ('open', 'closed')", name="ck_savings_pockets_status"),
    )
    op.create_index("ix_savings_pockets_user_status", "savings_pockets", ["user_id", "status"])

    op.create_table(
        "savings_pocket_entries",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column(
            "pocket_id",
            _UUID,
            sa.ForeignKey("savings_pockets.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "user_id", _UUID, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
        ),
        sa.Column("kind", sa.String(length=12), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("pocket_balance_after", sa.Numeric(14, 2), nullable=False),
        sa.Column(
            "transaction_id",
            _UUID,
            sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("amount > 0", name="ck_pocket_entries_amount_positive"),
        sa.CheckConstraint(
            "pocket_balance_after >= 0", name="ck_pocket_entries_balance_after_non_negative"
        ),
        sa.CheckConstraint(
            "kind IN ('deposit', 'withdrawal', 'close', 'shortfall')",
            name="ck_pocket_entries_kind",
        ),
        sa.UniqueConstraint("user_id", "idempotency_key", name="uq_pocket_entries_user_key"),
    )
    op.create_index(
        "ix_pocket_entries_pocket_created",
        "savings_pocket_entries",
        ["pocket_id", "created_at"],
    )
    op.execute(_GUARD_FUNCTION)
    op.execute(_ROW_TRIGGER)


def downgrade() -> None:
    bind = op.get_bind()
    held = bind.execute(
        sa.text("SELECT count(*) FROM savings_pockets WHERE balance > 0")
    ).scalar()
    if held:
        raise RuntimeError(
            f"refusing to drop savings_pockets: {held} pockets still hold money. "
            "Move it back to the balance and close them first (plan 9)."
        )
    op.drop_index("ix_pocket_entries_pocket_created", table_name="savings_pocket_entries")
    # Dropping the table drops its trigger; then drop the function.
    op.drop_table("savings_pocket_entries")
    op.execute("DROP FUNCTION IF EXISTS savings_pocket_entries_block_mutation()")
    op.drop_index("ix_savings_pockets_user_status", table_name="savings_pockets")
    op.drop_table("savings_pockets")
    op.drop_constraint("wallet_pockets_total_non_negative", "wallets", type_="check")
    op.drop_column("wallets", "pockets_total")
    # tx_type_enum keeps 'pocket_deposit' and 'pocket_withdrawal' (see above).
