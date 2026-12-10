"""virtual cards: cards, card_transfers, card_payments, card_payment_reports

Virtual cards plan Task C2 (section 4.2). Four new tables and four new
transaction types (``card_fee``, ``card_fee_refund``, ``card_funding``,
``card_unfunding``). No column for a card number, CVV, expiry or PIN.
A user holds at most one live card (partial unique index).

Downgrade drops the tables. Run it only after every card is terminated
(plan section 9); the enum values stay (Postgres cannot drop one, and nothing
references them once the code is rolled back).

Revision ID: 202612230001
Revises: 202612200003
Create Date: 2026-12-23 00:01:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612230001"
down_revision = "202612200003"
branch_labels = None
depends_on = None

_UUID = postgresql.UUID(as_uuid=True)


def _ts(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _stamps() -> list[sa.Column]:
    return [
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    ]


def _fk(name: str, target: str, nullable: bool = False) -> sa.Column:
    return sa.Column(name, _UUID, sa.ForeignKey(target, ondelete="RESTRICT"), nullable=nullable)


def upgrade() -> None:
    # ADD VALUE cannot run inside a transaction block on older Postgres.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'card_fee'")
        op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'card_fee_refund'")
        op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'card_funding'")
        op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'card_unfunding'")

    op.create_table(
        "cards",
        sa.Column("id", _UUID, primary_key=True),
        _fk("user_id", "users.id"),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("anchor_card_id", sa.String(64), nullable=True),
        sa.Column("anchor_customer_id", sa.String(64), nullable=False),
        sa.Column("deposit_account_id", sa.String(64), nullable=False),
        sa.Column("product_name", sa.String(64), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False, server_default="NGN"),
        sa.Column("brand", sa.String(20), nullable=True),
        sa.Column("last4", sa.String(4), nullable=True),
        sa.Column("masked_pan", sa.String(24), nullable=True),
        _ts("user_frozen_at"),
        _ts("compliance_frozen_at"),
        sa.Column("compliance_freeze_error", sa.String(120), nullable=True),
        _fk("fee_transaction_id", "transactions.id", nullable=True),
        _fk("fee_refund_transaction_id", "transactions.id", nullable=True),
        sa.Column("balance_cached", sa.Numeric(14, 2), nullable=False, server_default="0"),
        _ts("balance_checked_at"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        _ts("next_attempt_at"),
        sa.Column("last_error", sa.String(120), nullable=True),
        sa.Column("failure_reason", sa.String(60), nullable=True),
        _ts("activated_at"),
        _ts("failed_at"),
        _ts("terminated_at"),
        *_stamps(),
        sa.CheckConstraint(
            "status IN ('creating', 'active', 'frozen', 'compliance_frozen', "
            "'terminating', 'terminated', 'failed')",
            name="ck_cards_status",
        ),
        sa.CheckConstraint("last4 IS NULL OR length(last4) = 4", name="ck_cards_last4"),
        sa.UniqueConstraint("anchor_card_id", name="uq_cards_anchor_card_id"),
        sa.UniqueConstraint("fee_transaction_id", name="uq_cards_fee_transaction_id"),
        sa.UniqueConstraint("fee_refund_transaction_id", name="uq_cards_fee_refund_transaction_id"),
    )
    op.create_index("ix_cards_user_id", "cards", ["user_id"])
    op.create_index("ix_cards_status_next_attempt", "cards", ["status", "next_attempt_at"])
    op.create_index(
        "uq_cards_one_live_per_user",
        "cards",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("status NOT IN ('terminated', 'failed')"),
    )

    op.create_table(
        "card_transfers",
        sa.Column("id", _UUID, primary_key=True),
        _fk("card_id", "cards.id"),
        _fk("user_id", "users.id"),
        _fk("transaction_id", "transactions.id"),
        sa.Column("direction", sa.String(8), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("amount_kobo", sa.BigInteger(), nullable=False),
        sa.Column("reference", sa.String(64), nullable=False),
        sa.Column("anchor_transfer_id", sa.String(64), nullable=True),
        sa.Column("failure_reason", sa.String(60), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        _ts("next_attempt_at"),
        sa.Column("last_error", sa.String(120), nullable=True),
        _ts("alerted_at"),
        _ts("completed_at"),
        *_stamps(),
        sa.CheckConstraint("direction IN ('fund', 'unfund')", name="ck_card_transfers_direction"),
        sa.CheckConstraint(
            "status IN ('pending', 'submitted', 'completed', 'failed')",
            name="ck_card_transfers_status",
        ),
        sa.CheckConstraint("amount_kobo > 0", name="ck_card_transfers_amount_positive"),
        sa.UniqueConstraint("reference", name="uq_card_transfers_reference"),
        sa.UniqueConstraint("anchor_transfer_id", name="uq_card_transfers_anchor_transfer_id"),
        sa.UniqueConstraint("transaction_id", name="uq_card_transfers_transaction_id"),
    )
    op.create_index("ix_card_transfers_card_id", "card_transfers", ["card_id"])
    op.create_index("ix_card_transfers_user_id", "card_transfers", ["user_id"])
    op.create_index(
        "ix_card_transfers_status_next", "card_transfers", ["status", "next_attempt_at"]
    )

    op.create_table(
        "card_payments",
        sa.Column("id", _UUID, primary_key=True),
        _fk("card_id", "cards.id"),
        _fk("user_id", "users.id"),
        sa.Column("anchor_payment_id", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("currency", sa.String(3), nullable=True),
        sa.Column("amount_authorized", sa.Numeric(14, 2), nullable=False),
        sa.Column("amount_settled", sa.Numeric(14, 2), nullable=True),
        sa.Column("amount_refunded", sa.Numeric(14, 2), nullable=True),
        sa.Column("amount_reversed", sa.Numeric(14, 2), nullable=True),
        sa.Column("merchant_name", sa.String(140), nullable=True),
        sa.Column("merchant_category_code", sa.String(8), nullable=True),
        sa.Column("merchant_country", sa.String(56), nullable=True),
        sa.Column("decline_reason", sa.String(60), nullable=True),
        _ts("transaction_date", nullable=False),
        sa.Column("last_event", sa.String(40), nullable=True),
        *_stamps(),
        sa.UniqueConstraint("anchor_payment_id", name="uq_card_payments_anchor_payment_id"),
    )
    op.create_index("ix_card_payments_user_id", "card_payments", ["user_id"])
    op.create_index("ix_card_payments_card_date", "card_payments", ["card_id", "transaction_date"])

    op.create_table(
        "card_payment_reports",
        sa.Column("id", _UUID, primary_key=True),
        _fk("card_payment_id", "card_payments.id"),
        _fk("user_id", "users.id"),
        sa.Column("reason", sa.String(20), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("resolution_note", sa.String(500), nullable=True),
        _fk("admin_id", "admin_users.id", nullable=True),
        _ts("resolved_at"),
        *_stamps(),
        sa.CheckConstraint(
            "reason IN ('not_recognised', 'not_received', 'wrong_amount', "
            "'charged_twice', 'other')",
            name="ck_card_reports_reason",
        ),
        sa.CheckConstraint(
            "status IN ('open', 'with_anchor', 'resolved', 'rejected')",
            name="ck_card_reports_status",
        ),
    )
    op.create_index("ix_card_payment_reports_user_id", "card_payment_reports", ["user_id"])
    op.create_index(
        "ix_card_reports_status_created", "card_payment_reports", ["status", "created_at"]
    )
    op.create_index(
        "uq_card_reports_one_open_per_payment",
        "card_payment_reports",
        ["card_payment_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('open', 'with_anchor')"),
    )


def downgrade() -> None:
    op.drop_table("card_payment_reports")
    op.drop_table("card_payments")
    op.drop_table("card_transfers")
    op.drop_table("cards")
