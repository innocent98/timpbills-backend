"""anchor bank out: transfer/fee/levy types, nip outbox, counterparties

Revision ID: 202612090001
Revises: 202612080001
Create Date: 2026-12-09 00:01:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612090001"
down_revision = "202612080001"
branch_labels = None
depends_on = None

_NIP_STATUS = ("sending", "pending", "successful", "failed", "reversed")


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"

    if is_pg:
        # ADD VALUE cannot run inside a transaction block on older Postgres,
        # so run it in autocommit.
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'bank_transfer'")
            op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'transfer_fee'")
            op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'levy'")
            op.execute("ALTER TYPE book_purpose_enum ADD VALUE IF NOT EXISTS 'fee'")
        postgresql.ENUM(*_NIP_STATUS, name="nip_status_enum", create_type=True).create(
            bind, checkfirst=True
        )

    uuid_t = postgresql.UUID(as_uuid=True)
    status_t = (
        postgresql.ENUM(*_NIP_STATUS, name="nip_status_enum", create_type=False)
        if is_pg
        else sa.String()
    )

    op.create_table(
        "anchor_counterparties",
        sa.Column("id", uuid_t, primary_key=True),
        sa.Column("bank_code", sa.String(10), nullable=False),
        sa.Column("account_number", sa.String(10), nullable=False),
        sa.Column("account_name", sa.String(255), nullable=False),
        sa.Column("anchor_counterparty_id", sa.String(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("bank_code", "account_number", name="uq_anchor_counterparty_bank_account"),
    )

    def tx_fk(name, nullable):
        return sa.Column(
            name,
            uuid_t,
            sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
            nullable=nullable,
        )

    op.create_table(
        "anchor_nip_transfers",
        sa.Column("id", uuid_t, primary_key=True),
        sa.Column(
            "user_id", uuid_t, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
        ),
        tx_fk("transaction_id", False),
        tx_fk("fee_transaction_id", True),
        tx_fk("levy_transaction_id", True),
        sa.Column(
            "counterparty_id",
            uuid_t,
            sa.ForeignKey("anchor_counterparties.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("amount_kobo", sa.BigInteger(), nullable=False),
        sa.Column("fee_kobo", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("levy_kobo", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("base_reference", sa.String(64), nullable=False),
        sa.Column("last_attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("anchor_transfer_id", sa.String(), nullable=True),
        sa.Column("status", status_t, nullable=False),
        sa.Column("failure_reason", sa.String(60), nullable=True),
        sa.Column("next_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("checks", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("stuck_alerted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("session_id", sa.String(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("transaction_id", name="uq_anchor_nip_transfers_transaction_id"),
        sa.UniqueConstraint("base_reference", name="uq_anchor_nip_transfers_base_reference"),
        sa.CheckConstraint("amount_kobo > 0", name="ck_nip_amount_positive"),
        sa.CheckConstraint("fee_kobo >= 0", name="ck_nip_fee_non_negative"),
        sa.CheckConstraint("levy_kobo >= 0", name="ck_nip_levy_non_negative"),
    )
    op.create_index("ix_anchor_nip_transfers_user_id", "anchor_nip_transfers", ["user_id"])
    op.create_index("ix_nip_status_next_check", "anchor_nip_transfers", ["status", "next_check_at"])
    not_null = sa.text("anchor_transfer_id IS NOT NULL")
    op.create_index(
        "uq_anchor_nip_transfers_anchor_transfer_id",
        "anchor_nip_transfers",
        ["anchor_transfer_id"],
        unique=True,
        postgresql_where=not_null,
        sqlite_where=not_null,
    )


def downgrade() -> None:
    bind = op.get_bind()
    op.drop_index("uq_anchor_nip_transfers_anchor_transfer_id", table_name="anchor_nip_transfers")
    op.drop_index("ix_nip_status_next_check", table_name="anchor_nip_transfers")
    op.drop_index("ix_anchor_nip_transfers_user_id", table_name="anchor_nip_transfers")
    op.drop_table("anchor_nip_transfers")
    op.drop_table("anchor_counterparties")
    if bind.dialect.name == "postgresql":
        postgresql.ENUM(*_NIP_STATUS, name="nip_status_enum").drop(bind, checkfirst=True)
    # Postgres cannot drop enum values: 'bank_transfer', 'transfer_fee', 'levy' and
    # 'fee' stay on their enums. Harmless once the app code is rolled back.
