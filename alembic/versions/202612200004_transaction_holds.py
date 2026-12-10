"""transaction holds: payment holds, payment reviews, step-up grants, wallet
holds, transaction flags, admin notes

AML plan Task 6b. All new tables; nothing existing is altered. A downgrade
drops them, which forgets every open hold: payments held for review would go
through and held wallet money would become spendable. Release or block open
holds first if a downgrade is ever needed on a live database.

Revision ID: 202612200004
Revises: 202612200101
Create Date: 2026-12-20 00:04:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612200004"
down_revision = "202612200101"
branch_labels = None
depends_on = None

_UUID = postgresql.UUID(as_uuid=True)


def _ts(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _admin_fk(name: str, nullable: bool) -> sa.Column:
    return sa.Column(
        name, _UUID, sa.ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=nullable
    )


def _user_fk() -> sa.Column:
    return sa.Column(
        "user_id", _UUID, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "payment_reviews",
        sa.Column("id", _UUID, primary_key=True),
        _user_fk(),
        sa.Column("min_amount", sa.Numeric(14, 2), nullable=False, server_default="0"),
        sa.Column("reason_code", sa.String(length=32), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("case_id", _UUID, nullable=True),
        _admin_fk("placed_by", False),
        _ts("created_at", False),
        _ts("ends_at"),
        _ts("ended_at"),
        _admin_fk("ended_by", True),
        sa.Column("end_reason", sa.Text(), nullable=True),
        sa.CheckConstraint("min_amount >= 0", name="ck_payment_reviews_min_amount"),
    )
    op.create_index("ix_payment_reviews_user_ended", "payment_reviews", ["user_id", "ended_at"])

    op.create_table(
        "transaction_holds",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("reference", sa.String(length=24), nullable=False, unique=True),
        _user_fk(),
        sa.Column("rail", sa.String(length=32), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("counterparty_key", sa.String(length=80), nullable=True),
        sa.Column("counterparty_name", sa.String(length=140), nullable=True),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("rule_code", sa.String(length=16), nullable=True),
        sa.Column(
            "payment_review_id",
            _UUID,
            sa.ForeignKey("payment_reviews.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        _ts("created_at", False),
        _ts("decided_at"),
        _admin_fk("decided_by", True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.Column("notify", sa.Boolean(), nullable=True),
        _ts("release_expires_at"),
        _ts("release_used_at"),
        sa.CheckConstraint(
            "status IN ('pending', 'released', 'blocked')", name="ck_tx_holds_status"
        ),
        sa.CheckConstraint(
            "source IN ('payment_review', 'rule', 'watchlist')", name="ck_tx_holds_source"
        ),
        sa.CheckConstraint("amount > 0", name="ck_tx_holds_amount_positive"),
    )
    op.create_index(
        "uq_tx_holds_pending_fingerprint",
        "transaction_holds",
        ["fingerprint"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index("ix_tx_holds_status_created", "transaction_holds", ["status", "created_at"])
    op.create_index("ix_tx_holds_user_created", "transaction_holds", ["user_id", "created_at"])
    op.create_index(
        "ix_tx_holds_fingerprint_status", "transaction_holds", ["fingerprint", "status"]
    )

    op.create_table(
        "step_up_grants",
        sa.Column("id", _UUID, primary_key=True),
        _user_fk(),
        sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("methods", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="issued"),
        _ts("created_at", False),
        _ts("expires_at", False),
        _ts("verified_at"),
        _ts("used_at"),
        sa.CheckConstraint(
            "status IN ('issued', 'verified', 'used')", name="ck_step_up_grants_status"
        ),
    )
    op.create_index("ix_step_up_grants_user_created", "step_up_grants", ["user_id", "created_at"])

    op.create_table(
        "wallet_holds",
        sa.Column("id", _UUID, primary_key=True),
        _user_fk(),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("reason_code", sa.String(length=32), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("case_id", _UUID, nullable=True),
        sa.Column("notify", sa.Boolean(), nullable=False, server_default=sa.true()),
        _admin_fk("placed_by", False),
        _ts("created_at", False),
        _ts("expires_at"),
        _ts("released_at"),
        _admin_fk("released_by", True),
        sa.Column("release_reason", sa.Text(), nullable=True),
        sa.CheckConstraint("amount > 0", name="ck_wallet_holds_amount_positive"),
    )
    op.create_index("ix_wallet_holds_user_released", "wallet_holds", ["user_id", "released_at"])
    op.create_index("ix_wallet_holds_created", "wallet_holds", ["created_at"])

    op.create_table(
        "transaction_flags",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column(
            "transaction_id",
            _UUID,
            sa.ForeignKey("transactions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("flag_type", sa.String(length=24), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        _admin_fk("set_by", False),
        _ts("created_at", False),
        _ts("cleared_at"),
        _admin_fk("cleared_by", True),
        sa.Column("clear_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "flag_type IN ('suspicious', 'review', 'customer_dispute', 'other')",
            name="ck_tx_flags_type",
        ),
    )
    op.create_index("ix_tx_flags_tx_cleared", "transaction_flags", ["transaction_id", "cleared_at"])
    op.create_index("ix_tx_flags_created", "transaction_flags", ["created_at"])

    op.create_table(
        "admin_notes",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("target_type", sa.String(length=16), nullable=False),
        sa.Column("target_id", sa.String(length=64), nullable=False),
        _admin_fk("author_id", False),
        sa.Column("body", sa.Text(), nullable=False),
        _ts("created_at", False),
        sa.CheckConstraint(
            "target_type IN ('user', 'transaction', 'report', 'case')",
            name="ck_admin_notes_target_type",
        ),
    )
    op.create_index(
        "ix_admin_notes_target_created", "admin_notes", ["target_type", "target_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_table("admin_notes")
    op.drop_table("transaction_flags")
    op.drop_table("wallet_holds")
    op.drop_table("step_up_grants")
    op.drop_table("transaction_holds")
    op.drop_table("payment_reviews")
