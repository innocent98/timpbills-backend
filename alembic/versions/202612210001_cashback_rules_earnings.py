"""cashback_rules and earnings (Earn ledger, plan section 8.4)

Revision ID: 202612210001
Revises: 202612190001
Create Date: 2026-12-21 00:01:00.000000

Seeds the handoff cashback rates as ceilings. Each is later clipped to half of
the commission VTPass really paid on the bill, so a rate here is the most a
user can get, never a promise. Card cashback stays off (no known funding).
"""

from datetime import UTC, datetime
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612210001"
down_revision = "202612190001"
branch_labels = None
depends_on = None


_SEED = [
    # service_key, mode, rate, min_amount, cap_group, daily_cap, monthly_cap, enabled
    ("airtime", "percent", "2", "0", "airtime_data", "200", None, True),
    ("data", "percent", "2", "0", "airtime_data", "200", None, True),
    ("electricity", "flat", "50", "5000", "electricity", None, None, True),
    ("cable", "percent", "1", "0", "cable", None, None, True),
    ("card", "percent", "1", "0", "card", None, "1000", False),
]


def upgrade() -> None:
    rules = op.create_table(
        "cashback_rules",
        sa.Column("service_key", sa.String(32), primary_key=True),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("rate", sa.Numeric(10, 4), nullable=False),
        sa.Column("min_amount", sa.Numeric(14, 2), nullable=False, server_default="0"),
        sa.Column("cap_group", sa.String(32), nullable=False),
        sa.Column("daily_cap", sa.Numeric(14, 2), nullable=True),
        sa.Column("monthly_cap", sa.Numeric(14, 2), nullable=True),
        sa.Column("max_commission_share", sa.Numeric(5, 4), nullable=False, server_default="0.5"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("mode in ('percent', 'flat')", name="ck_cashback_rules_mode"),
        sa.CheckConstraint("rate >= 0", name="ck_cashback_rules_rate"),
        sa.CheckConstraint(
            "max_commission_share >= 0 and max_commission_share <= 1",
            name="ck_cashback_rules_share",
        ),
    )
    op.create_table(
        "earnings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="accrued"),
        sa.Column("source_reference", sa.String(64), nullable=False),
        sa.Column("period_key", sa.String(16), nullable=False, server_default=""),
        sa.Column("service_key", sa.String(32), nullable=True),
        sa.Column("cap_group", sa.String(32), nullable=True),
        sa.Column("lagos_day", sa.String(10), nullable=True),
        sa.Column("detail", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("moved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "moved_tx_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("void_reason", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "user_id", "kind", "source_reference", "period_key", name="uq_earnings_source"
        ),
        sa.CheckConstraint("amount > 0", name="ck_earnings_amount_positive"),
        sa.CheckConstraint(
            "kind in ('cashback', 'referral', 'milestone', 'task')", name="ck_earnings_kind"
        ),
        sa.CheckConstraint("status in ('accrued', 'moved', 'void')", name="ck_earnings_status"),
    )
    op.create_index("ix_earnings_user_status", "earnings", ["user_id", "status"])
    op.create_index("ix_earnings_user_group_day", "earnings", ["user_id", "cap_group", "lagos_day"])

    now = datetime.now(UTC)
    op.bulk_insert(
        rules,
        [
            {
                "service_key": key,
                "mode": mode,
                "rate": Decimal(rate),
                "min_amount": Decimal(min_amount),
                "cap_group": group,
                "daily_cap": Decimal(daily) if daily else None,
                "monthly_cap": Decimal(monthly) if monthly else None,
                "max_commission_share": Decimal("0.5"),
                "enabled": enabled,
                "created_at": now,
                "updated_at": now,
            }
            for key, mode, rate, min_amount, group, daily, monthly, enabled in _SEED
        ],
    )


def downgrade() -> None:
    op.drop_index("ix_earnings_user_group_day", table_name="earnings")
    op.drop_index("ix_earnings_user_status", table_name="earnings")
    op.drop_table("earnings")
    op.drop_table("cashback_rules")
