"""business merchant QR: payment outbox, business side facts, merchant requests (Task B8)

Revision ID: 202612250006
Revises: 202612250005
Create Date: 2026-12-11
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612250006"
down_revision = "202612250005"
branch_labels = None
depends_on = None

_UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_table(
        "business_payments",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column(
            "payer_user_id", _UUID, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
        ),
        sa.Column(
            "business_id",
            _UUID,
            sa.ForeignKey("businesses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "business_account_id",
            _UUID,
            sa.ForeignKey("business_accounts.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "transaction_id",
            _UUID,
            sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "qr_request_id",
            _UUID,
            sa.ForeignKey("qr_payment_requests.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("status", sa.String(12), nullable=False, server_default="pending"),
        sa.Column("amount_kobo", sa.BigInteger(), nullable=False),
        sa.Column("reference", sa.String(64), nullable=False),
        sa.Column("anchor_transfer_id", sa.String(64), nullable=True),
        sa.Column("owner_payment", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("failure_reason", sa.String(60), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(120), nullable=True),
        sa.Column("alerted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'submitted', 'completed', 'failed')",
            name="ck_business_payments_status",
        ),
        sa.CheckConstraint("amount_kobo > 0", name="ck_business_payments_amount_positive"),
        sa.UniqueConstraint("reference", name="uq_business_payments_reference"),
        sa.UniqueConstraint("anchor_transfer_id", name="uq_business_payments_anchor_transfer_id"),
        sa.UniqueConstraint("transaction_id", name="uq_business_payments_transaction_id"),
    )
    op.create_index(
        "ix_business_payments_status_next", "business_payments", ["status", "next_attempt_at"]
    )
    op.create_index(
        "ix_business_payments_account_status",
        "business_payments",
        ["business_account_id", "status"],
    )
    op.create_index(
        "ix_business_payments_payer_status", "business_payments", ["payer_user_id", "status"]
    )

    op.create_table(
        "business_payment_facts",
        sa.Column(
            "ledger_entry_id",
            _UUID,
            sa.ForeignKey("business_ledger_entries.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column(
            "business_id",
            _UUID,
            sa.ForeignKey("businesses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "payer_transaction_id",
            _UUID,
            sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("direction", sa.String(4), nullable=False, server_default="in"),
        sa.Column("counterparty_key", sa.String(80), nullable=False),
        sa.Column("counterparty_name", sa.String(140), nullable=True),
        sa.Column("owner_payment", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("device_id", sa.String(64), nullable=True),
        sa.Column("ip_address", sa.String(45), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("direction = 'in'", name="ck_business_payment_facts_direction"),
    )
    op.create_index(
        "ix_business_payment_facts_business_created",
        "business_payment_facts",
        ["business_id", "created_at"],
    )
    op.create_index(
        "ix_business_payment_facts_counterparty_created",
        "business_payment_facts",
        ["counterparty_key", "created_at"],
    )

    op.add_column(
        "qr_payment_requests",
        sa.Column(
            "business_id",
            _UUID,
            sa.ForeignKey(
                "businesses.id",
                ondelete="RESTRICT",
                name="fk_qr_payment_requests_business_id",
            ),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_qr_payment_requests_business_id", "qr_payment_requests", type_="foreignkey"
    )
    op.drop_column("qr_payment_requests", "business_id")
    op.drop_index(
        "ix_business_payment_facts_counterparty_created", table_name="business_payment_facts"
    )
    op.drop_index("ix_business_payment_facts_business_created", table_name="business_payment_facts")
    op.drop_table("business_payment_facts")
    op.drop_index("ix_business_payments_payer_status", table_name="business_payments")
    op.drop_index("ix_business_payments_account_status", table_name="business_payments")
    op.drop_index("ix_business_payments_status_next", table_name="business_payments")
    op.drop_table("business_payments")
