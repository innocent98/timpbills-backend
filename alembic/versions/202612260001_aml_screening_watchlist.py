"""AML Task 10: internal watch list and screening results

Rule R13 raises into ``aml_alerts``, which Task 7 (202612250007) creates.

Revision ID: 202612260001
Revises: 202612250007
Create Date: 2026-12-11
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612260001"
down_revision = "202612250007"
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
