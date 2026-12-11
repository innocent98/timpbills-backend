"""AML Task 10: alerts table, internal watch list, screening results

``aml_alerts`` carries the plan's alert columns (4.3) so rule R13 can be
raised before the monitoring engine (Task 7) exists; Task 7 builds on it.

Revision ID: 202612260001
Revises: 202612250006
Create Date: 2026-12-11
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612260001"
down_revision = "202612250006"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_UUID = postgresql.UUID(as_uuid=True)


def _admin_fk(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(
        name, _UUID, sa.ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=nullable
    )


def upgrade() -> None:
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

    op.create_table(
        "watchlist_entries",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("value_key", sa.String(128), nullable=False),
        sa.Column("display", sa.String(160), nullable=False),
        sa.Column("subject", sa.String(160), nullable=True),
        sa.Column("list_type", sa.String(16), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        _admin_fk("added_by", nullable=False),
        sa.Column(
            "approval_id",
            _UUID,
            sa.ForeignKey("admin_approvals.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        _admin_fk("removed_by"),
        sa.Column(
            "removal_approval_id",
            _UUID,
            sa.ForeignKey("admin_approvals.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("removal_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "kind IN ('name', 'account', 'phone', 'user')", name="ck_watchlist_entries_kind"
        ),
        sa.CheckConstraint(
            "list_type IN ('internal', 'sanctions', 'pep', 'law_enforcement')",
            name="ck_watchlist_entries_list_type",
        ),
    )
    op.create_index(
        "uq_watchlist_entries_live_value",
        "watchlist_entries",
        ["kind", "value_key"],
        unique=True,
        postgresql_where=sa.text("removed_at IS NULL"),
    )
    op.create_index("ix_watchlist_entries_value", "watchlist_entries", ["value_key"])

    op.create_table(
        "screening_results",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("subject_type", sa.String(24), nullable=False),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("user_id", _UUID, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("context", sa.String(16), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("outcome", sa.String(8), nullable=False),
        sa.Column("matches", _JSON, nullable=False, server_default=sa.text("'[]'")),
        sa.Column(
            "alert_id", _UUID, sa.ForeignKey("aml_alerts.id", ondelete="RESTRICT"), nullable=True
        ),
        sa.Column(
            "transaction_hold_id",
            _UUID,
            sa.ForeignKey("transaction_holds.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        _admin_fk("checked_by"),
        sa.Column("resolution", sa.String(16), nullable=True),
        _admin_fk("resolved_by"),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolution_note", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "subject_type IN ('user', 'counterparty', 'business_officer')",
            name="ck_screening_results_subject_type",
        ),
        sa.CheckConstraint(
            "context IN ('onboarding', 'payment', 'manual', 'business')",
            name="ck_screening_results_context",
        ),
        sa.CheckConstraint(
            "outcome IN ('clear', 'match', 'error')", name="ck_screening_results_outcome"
        ),
        sa.CheckConstraint(
            "resolution IS NULL OR resolution IN ('open', 'false_positive', 'confirmed')",
            name="ck_screening_results_resolution",
        ),
    )
    op.create_index(
        "ix_screening_results_user_checked", "screening_results", ["user_id", "checked_at"]
    )
    op.create_index(
        "ix_screening_results_subject", "screening_results", ["subject_type", "subject_id"]
    )
    op.create_index(
        "ix_screening_results_resolution", "screening_results", ["resolution", "checked_at"]
    )


def downgrade() -> None:
    op.drop_table("screening_results")
    op.drop_table("watchlist_entries")
    op.drop_table("aml_alerts")
