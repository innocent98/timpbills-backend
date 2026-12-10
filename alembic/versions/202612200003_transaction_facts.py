"""transaction facts: transaction_facts + user_devices

AML plan Task 6a. ``transaction_facts`` is a side table with one row per
transaction (direction, counterparty key, device, ip, build) so the hot
``transactions`` table is not altered; new rows are written with the
transaction, older ones by ``scripts/backfill_transaction_facts.py``.
``user_devices`` records which app install (``X-Device-Id``) each user signs
in from. Both are monitoring data: a downgrade drops them, and the device and
ip history cannot be rebuilt afterwards (the counterparty facts can, by the
backfill).

Revision ID: 202612200003
Revises: 202612190001
Create Date: 2026-12-20 00:03:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612200003"
down_revision = "202612190001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "transaction_facts",
        sa.Column(
            "transaction_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("transactions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("direction", sa.String(length=8), nullable=False),
        sa.Column("counterparty_key", sa.String(length=80), nullable=True),
        sa.Column("counterparty_name", sa.String(length=140), nullable=True),
        sa.Column("counterparty_mask", sa.String(length=24), nullable=True),
        sa.Column("device_id", sa.String(length=64), nullable=True),
        sa.Column("ip_address", sa.String(length=45), nullable=True),
        sa.Column("app_build", sa.Integer(), nullable=True),
        sa.Column("app_platform", sa.String(length=16), nullable=True),
        sa.Column("source", sa.String(length=8), nullable=False, server_default="live"),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("direction IN ('in', 'out', 'internal')", name="ck_tx_facts_direction"),
        sa.CheckConstraint("source IN ('live', 'backfill')", name="ck_tx_facts_source"),
    )
    op.create_index(
        "ix_tx_facts_counterparty_created",
        "transaction_facts",
        ["counterparty_key", "created_at"],
    )
    op.create_index(
        "ix_tx_facts_user_counterparty", "transaction_facts", ["user_id", "counterparty_key"]
    )
    op.create_index("ix_tx_facts_device_created", "transaction_facts", ["device_id", "created_at"])
    op.create_index("ix_tx_facts_ip_created", "transaction_facts", ["ip_address", "created_at"])

    op.create_table(
        "user_devices",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("device_id", sa.String(length=64), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_ip", sa.String(length=45), nullable=True),
        sa.Column("app_build", sa.Integer(), nullable=True),
        sa.Column("app_platform", sa.String(length=16), nullable=True),
        sa.UniqueConstraint("user_id", "device_id", name="uq_user_devices_user_device"),
    )
    op.create_index(
        "ix_user_devices_device_last_seen", "user_devices", ["device_id", "last_seen_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_user_devices_device_last_seen", table_name="user_devices")
    op.drop_table("user_devices")
    op.drop_index("ix_tx_facts_ip_created", table_name="transaction_facts")
    op.drop_index("ix_tx_facts_device_created", table_name="transaction_facts")
    op.drop_index("ix_tx_facts_user_counterparty", table_name="transaction_facts")
    op.drop_index("ix_tx_facts_counterparty_created", table_name="transaction_facts")
    op.drop_table("transaction_facts")
