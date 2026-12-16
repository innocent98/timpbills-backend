"""qr pay: qr_profiles, qr_payment_requests, qr_business_name_events

The Timpbills QR (scan to pay). ``qr_profiles`` holds the per-user code epochs
("reset my code") and the optional business name; ``qr_payment_requests`` the
single-use request QRs; ``qr_business_name_events`` the audit trail of business
name changes. Plan: docs/superpowers/plans/2026-12-10-scan-to-pay.md.

Revision ID: 202612200101
Revises: 202612200003
Create Date: 2026-12-10 10:00:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612200101"
down_revision = "202612200003"
branch_labels = None
depends_on = None


def _ts() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "qr_profiles",
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("personal_epoch", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("business_epoch", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("business_name", sa.String(length=40), nullable=True),
        sa.Column("business_name_set_at", sa.DateTime(timezone=True), nullable=True),
        *_ts(),
        sa.CheckConstraint(
            "personal_epoch BETWEEN 0 AND 65535", name="ck_qr_profile_personal_epoch"
        ),
        sa.CheckConstraint(
            "business_epoch BETWEEN 0 AND 65535", name="ck_qr_profile_business_epoch"
        ),
    )
    op.create_table(
        "qr_payment_requests",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "requester_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("business", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "payer_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("paying_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "transaction_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        *_ts(),
        sa.CheckConstraint("amount > 0", name="ck_qr_request_amount_positive"),
        sa.CheckConstraint(
            "status IN ('pending', 'paying', 'paid', 'cancelled', 'expired')",
            name="ck_qr_request_status",
        ),
        sa.CheckConstraint(
            "payer_id IS NULL OR payer_id <> requester_id", name="ck_qr_request_not_self"
        ),
    )
    op.create_index(
        "ix_qr_requests_requester_status", "qr_payment_requests", ["requester_id", "status"]
    )
    op.create_index(
        "ix_qr_requests_requester_created", "qr_payment_requests", ["requester_id", "created_at"]
    )
    op.create_index(
        "uq_qr_requests_transaction",
        "qr_payment_requests",
        ["transaction_id"],
        unique=True,
        postgresql_where=sa.text("transaction_id IS NOT NULL"),
    )
    op.create_table(
        "qr_business_name_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("old_name", sa.String(length=40), nullable=True),
        sa.Column("new_name", sa.String(length=40), nullable=True),
        sa.Column("actor", sa.String(length=8), nullable=False),
        sa.Column("admin_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("actor IN ('user', 'admin')", name="ck_qr_business_name_event_actor"),
    )
    op.create_index(
        "ix_qr_business_name_events_user", "qr_business_name_events", ["user_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_qr_business_name_events_user", table_name="qr_business_name_events")
    op.drop_table("qr_business_name_events")
    op.drop_index("uq_qr_requests_transaction", table_name="qr_payment_requests")
    op.drop_index("ix_qr_requests_requester_created", table_name="qr_payment_requests")
    op.drop_index("ix_qr_requests_requester_status", table_name="qr_payment_requests")
    op.drop_table("qr_payment_requests")
    op.drop_table("qr_profiles")
