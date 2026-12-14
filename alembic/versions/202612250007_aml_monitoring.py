"""AML Task 7: monitoring rules and alerts

``aml_alerts`` (plan 4.3; screening, Task 10, raises R13 into it too) and
``aml_rules`` with the starting thresholds of the 14 rules the engine
evaluates. Changing a threshold later goes through the approval flow, never a
migration. The engine itself stays off until ``aml_engine_mode`` is changed.

Revision ID: 202612250007
Revises: 202612250006
Create Date: 2026-12-14
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612250007"
down_revision = "202612250006"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_UUID = postgresql.UUID(as_uuid=True)

# (code, name, description, severity, action, params)
SEED = [
    (
        "R01",
        "Many transfers in a short time",
        "Money sent many times within one hour or within 24 hours.",
        "medium",
        "alert",
        {"per_hour": 10, "per_day": 30},
    ),
    (
        "R02",
        "Daily limit nearly used up again and again",
        "Sending most of the daily limit on several days within a week.",
        "medium",
        "alert",
        {"percent_of_daily": 90, "days": 3, "window_days": 7},
    ),
    (
        "R03",
        "Transfers just under the limit",
        "Several transfers in a day, each just under the per transfer limit.",
        "medium",
        "alert",
        {"min_transfers": 3, "low_percent": 90, "high_percent": 100, "window_hours": 24},
    ),
    (
        "R04",
        "Money in and straight out again",
        "Large credits mostly sent on within an hour, repeatedly in a week.",
        "medium",
        "hold",
        {
            "min_inbound": "200000",
            "out_percent": 80,
            "within_minutes": 60,
            "min_times": 2,
            "window_days": 7,
            "high_times": 3,
            "high_min_inbound": "500000",
        },
    ),
    (
        "R05",
        "Many new recipients",
        "Money sent to several people or accounts never paid before.",
        "medium",
        "alert",
        {"min_new": 5, "window_hours": 24},
    ),
    (
        "R06",
        "Quiet account suddenly active",
        "No transaction for months, then a large amount within a day.",
        "medium",
        "alert",
        {"dormant_days": 90, "min_amount": "100000", "window_hours": 24},
    ),
    (
        "R07",
        "One large amount",
        "A single large transfer or credit.",
        "medium",
        "hold",
        {"medium_amount": "1000000", "high_amount": "3000000"},
    ),
    (
        "R08",
        "Repeated wrong PINs or failed face checks",
        "Repeated PIN lockouts or failed face checks, a sign someone else is trying.",
        "high",
        "alert",
        {"pin_lockouts": 3, "face_failures": 5, "window_days": 7},
    ),
    (
        "R09",
        "Device or address shared by accounts",
        "One phone used by several accounts, or many accounts on one network address.",
        "high",
        "alert",
        {
            "device_users": 3,
            "device_window_days": 30,
            "ip_users": 5,
            "ip_window_hours": 24,
            "ip_severity": "low",
        },
    ),
    (
        "R10",
        "Transfers to unrelated names",
        "Bank transfers to several names sharing no part with the sender's name.",
        "low",
        "alert",
        {"min_names": 3, "min_total": "200000", "window_days": 7},
    ),
    (
        "R11",
        "Money from many senders",
        "Credits from many different senders in a short time.",
        "medium",
        "alert",
        {"min_senders": 10, "window_hours": 24},
    ),
    (
        "R12",
        "New account sending a lot",
        "An account a few days old spending a large amount within a day.",
        "low",
        "alert",
        {"max_age_days": 7, "min_out": "50000", "window_hours": 24},
    ),
    (
        "R14",
        "Monitoring health",
        "Missing monitoring data, freeze mismatches, or the engine falling behind.",
        "high",
        "alert",
        {"cursor_max_age_minutes": 15},
    ),
    (
        "R15",
        "Protection turned off, then a large amount sent",
        "A protection is turned off, or a new device appears, and a large amount is sent "
        "within a day.",
        "medium",
        "alert",
        {"min_amount": "100000", "window_hours": 24},
    ),
]


def _admin_fk(name: str) -> sa.Column:
    return sa.Column(
        name, _UUID, sa.ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )


def upgrade() -> None:
    # The engine asks for everything new since its last run, across users.
    # Built first and CONCURRENTLY so payments keep writing; dropping first
    # clears the half built index a failed attempt would leave behind.
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_transactions_created_at",
            table_name="transactions",
            postgresql_concurrently=True,
            if_exists=True,
        )
        op.create_index(
            "ix_transactions_created_at",
            "transactions",
            ["created_at"],
            postgresql_concurrently=True,
        )
    op.create_table(
        "aml_alerts",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("rule_code", sa.String(16), nullable=False),
        sa.Column("user_id", _UUID, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("severity", sa.String(8), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="new"),
        sa.Column("shadow", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("context", _JSON, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("dedupe_key", sa.String(160), nullable=False),
        _admin_fk("assigned_to"),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        _admin_fk("closed_by"),
        sa.Column("closing_note", sa.Text(), nullable=True),
        sa.CheckConstraint("severity IN ('low', 'medium', 'high')", name="ck_aml_alerts_severity"),
        sa.CheckConstraint(
            "status IN ('new', 'in_review', 'closed_false_positive', 'closed_no_action', "
            "'escalated')",
            name="ck_aml_alerts_status",
        ),
        sa.UniqueConstraint("dedupe_key", name="aml_alerts_dedupe_key_key"),
    )
    op.create_index("ix_aml_alerts_status_created", "aml_alerts", ["status", "created_at"])
    op.create_index("ix_aml_alerts_user_created", "aml_alerts", ["user_id", "created_at"])
    op.create_index("ix_aml_alerts_rule_created", "aml_alerts", ["rule_code", "created_at"])

    rules = op.create_table(
        "aml_rules",
        sa.Column("code", sa.String(16), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("description", sa.String(500), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("severity", sa.String(8), nullable=False),
        sa.Column("action", sa.String(8), nullable=False, server_default="alert"),
        sa.Column("params", _JSON, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        _admin_fk("updated_by"),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("severity IN ('low', 'medium', 'high')", name="ck_aml_rules_severity"),
        sa.CheckConstraint("action IN ('alert', 'hold')", name="ck_aml_rules_action"),
    )
    op.bulk_insert(
        rules,
        [
            {
                "code": code,
                "name": name,
                "description": description,
                "severity": severity,
                "action": action,
                "params": params,
            }
            for code, name, description, severity, action, params in SEED
        ],
    )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_transactions_created_at",
            table_name="transactions",
            postgresql_concurrently=True,
            if_exists=True,
        )
    op.drop_table("aml_rules")
    op.drop_index("ix_aml_alerts_rule_created", table_name="aml_alerts")
    op.drop_index("ix_aml_alerts_user_created", table_name="aml_alerts")
    op.drop_index("ix_aml_alerts_status_created", table_name="aml_alerts")
    op.drop_table("aml_alerts")
