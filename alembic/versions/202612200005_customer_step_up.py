"""customer step-up (N18): user_security_settings, step_up_attempts,
security_events; step_up_grants gains reason and provider_reference

A downgrade drops the settings (every customer's Night Shield and Large amount
check turn off) and the face check history.

Revision ID: 202612200005
Revises: 202612200004
Create Date: 2026-12-20 00:05:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612200005"
down_revision = "202612200004"
branch_labels = None
depends_on = None

_UUID = postgresql.UUID(as_uuid=True)
_JSONB = postgresql.JSONB()


def _ts(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _user_fk(primary_key: bool = False) -> sa.Column:
    return sa.Column(
        "user_id",
        _UUID,
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        primary_key=primary_key,
    )


def upgrade() -> None:
    op.add_column("step_up_grants", sa.Column("reason", sa.String(length=32), nullable=True))
    op.add_column(
        "step_up_grants", sa.Column("provider_reference", sa.String(length=64), nullable=True)
    )
    op.create_unique_constraint(
        "uq_step_up_grants_provider_reference", "step_up_grants", ["provider_reference"]
    )

    op.create_table(
        "user_security_settings",
        _user_fk(primary_key=True),
        sa.Column("night_shield_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("night_start", sa.Time(), nullable=False),
        sa.Column("night_end", sa.Time(), nullable=False),
        sa.Column("night_amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("large_amount_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("large_amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("pending_change", _JSONB, nullable=True),
        _ts("pending_effective_at"),
        _ts("created_at", False),
        _ts("updated_at", False),
        sa.CheckConstraint("night_amount > 0", name="ck_user_security_settings_night_amount"),
        sa.CheckConstraint("large_amount > 0", name="ck_user_security_settings_large_amount"),
    )

    op.create_table(
        "step_up_attempts",
        sa.Column("id", _UUID, primary_key=True),
        _user_fk(),
        sa.Column(
            "grant_id",
            _UUID,
            sa.ForeignKey("step_up_grants.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("provider_reference", sa.String(length=64), nullable=False, unique=True),
        sa.Column("outcome", sa.String(length=8), nullable=False),
        sa.Column("failure_reason", sa.String(length=32), nullable=True),
        sa.Column("liveness_passed", sa.Boolean(), nullable=True),
        sa.Column("match_score", sa.Numeric(5, 2), nullable=True),
        _ts("created_at", False),
        sa.CheckConstraint("outcome IN ('passed', 'failed')", name="ck_step_up_attempts_outcome"),
    )
    op.create_index(
        "ix_step_up_attempts_user_created", "step_up_attempts", ["user_id", "created_at"]
    )

    op.create_table(
        "security_events",
        sa.Column("id", _UUID, primary_key=True),
        _user_fk(),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("detail", _JSONB, nullable=True),
        _ts("created_at", False),
    )
    op.create_index("ix_security_events_user_created", "security_events", ["user_id", "created_at"])
    op.create_index("ix_security_events_kind_created", "security_events", ["kind", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_security_events_kind_created", table_name="security_events")
    op.drop_index("ix_security_events_user_created", table_name="security_events")
    op.drop_table("security_events")
    op.drop_index("ix_step_up_attempts_user_created", table_name="step_up_attempts")
    op.drop_table("step_up_attempts")
    op.drop_table("user_security_settings")
    op.drop_constraint("uq_step_up_grants_provider_reference", "step_up_grants", type_="unique")
    op.drop_column("step_up_grants", "provider_reference")
    op.drop_column("step_up_grants", "reason")
