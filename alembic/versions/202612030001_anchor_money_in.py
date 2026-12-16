"""anchor money in: wallet provider, balance drift table, webhook replay bookkeeping

Revision ID: 202612030001
Revises: 202612020001
Create Date: 2026-12-03 00:01:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612030001"
down_revision = "202612020001"
branch_labels = None
depends_on = None

_PROVIDER_VALUES = ("paystack", "anchor")
_DRIFT_VALUES = ("suspect", "open", "acknowledged", "cleared")

_PROVIDER_CREATE = postgresql.ENUM(*_PROVIDER_VALUES, name="wallet_provider_enum", create_type=True)
_PROVIDER_COL = postgresql.ENUM(*_PROVIDER_VALUES, name="wallet_provider_enum", create_type=False)
_DRIFT_CREATE = postgresql.ENUM(*_DRIFT_VALUES, name="drift_status_enum", create_type=True)
_DRIFT_COL = postgresql.ENUM(*_DRIFT_VALUES, name="drift_status_enum", create_type=False)

_LIVE = sa.text("status IN ('suspect', 'open')")

# Note: notification_logs.event is a plain String column (not a Postgres enum),
# so no ALTER TYPE is needed for the new `anchor_money_received` event.


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    if is_pg:
        _PROVIDER_CREATE.create(bind, checkfirst=True)
        _DRIFT_CREATE.create(bind, checkfirst=True)
    provider_type = _PROVIDER_COL if is_pg else sa.String()
    drift_type = _DRIFT_COL if is_pg else sa.String()

    op.add_column(
        "wallets",
        sa.Column("provider", provider_type, nullable=False, server_default="paystack"),
    )
    op.add_column(
        "webhook_events",
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("webhook_events", sa.Column("last_error", sa.String(120), nullable=True))
    op.add_column(
        "anchor_accounts",
        sa.Column("reconciled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_anchor_accounts_reconciled_at", "anchor_accounts", ["reconciled_at"])

    op.create_table(
        "anchor_balance_drifts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "anchor_account_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("anchor_accounts.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("status", drift_type, nullable=False),
        sa.Column("anchor_available_kobo", sa.BigInteger(), nullable=True),
        sa.Column("mirror_kobo", sa.BigInteger(), nullable=True),
        sa.Column("diff_kobo", sa.BigInteger(), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("passes", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("acknowledged_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_anchor_balance_drifts_user_id", "anchor_balance_drifts", ["user_id"])
    op.create_index(
        "uq_drift_live_per_user",
        "anchor_balance_drifts",
        ["user_id"],
        unique=True,
        postgresql_where=_LIVE,
        sqlite_where=_LIVE,
    )


def downgrade() -> None:
    op.drop_index("uq_drift_live_per_user", table_name="anchor_balance_drifts")
    op.drop_index("ix_anchor_balance_drifts_user_id", table_name="anchor_balance_drifts")
    op.drop_table("anchor_balance_drifts")

    op.drop_index("ix_anchor_accounts_reconciled_at", table_name="anchor_accounts")
    op.drop_column("anchor_accounts", "reconciled_at")
    op.drop_column("webhook_events", "last_error")
    op.drop_column("webhook_events", "attempts")
    op.drop_column("wallets", "provider")

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        _DRIFT_CREATE.drop(bind, checkfirst=True)
        _PROVIDER_CREATE.drop(bind, checkfirst=True)
