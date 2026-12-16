"""user access state: users.access_state + reason columns, user_access_events

AML plan Task 5a. ``access_state`` is separate from ``is_active`` (account
deletion owns that flag). Every existing user starts ``active``.

Revision ID: 202612200001
Revises: 202612170001
Create Date: 2026-12-20 00:01:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612200001"
down_revision = "202612170001"
branch_labels = None
depends_on = None

_STATES = ("active", "restricted", "suspended", "closed")


def upgrade() -> None:
    state = postgresql.ENUM(*_STATES, name="user_access_state_enum")
    state.create(op.get_bind(), checkfirst=True)
    col_type = postgresql.ENUM(*_STATES, name="user_access_state_enum", create_type=False)

    op.add_column(
        "users",
        sa.Column("access_state", col_type, nullable=False, server_default="active"),
    )
    op.add_column("users", sa.Column("access_reason_code", sa.String(32), nullable=True))
    op.add_column(
        "users", sa.Column("access_changed_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "users",
        sa.Column(
            "access_changed_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "admin_users.id", ondelete="SET NULL", name="fk_users_access_changed_by"
            ),
            nullable=True,
        ),
    )
    # The admin console filters on "anyone not active"; that set is tiny.
    op.create_index(
        "ix_users_access_state_not_active",
        "users",
        ["access_state"],
        postgresql_where=sa.text("access_state <> 'active'"),
    )

    op.create_table(
        "user_access_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("from_state", col_type, nullable=False),
        sa.Column("to_state", col_type, nullable=False),
        sa.Column("reason_code", sa.String(32), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("notify", sa.Boolean(), nullable=False),
        sa.Column("notify_off_reason", sa.Text(), nullable=True),
        sa.Column(
            "actor_admin_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("admin_users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "approval_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("admin_approvals.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("case_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index(
        "ix_user_access_events_user_created", "user_access_events", ["user_id", "created_at"]
    )


def downgrade() -> None:
    # Refuse to drop restrictions silently: a downgrade with a non-active user
    # would put a suspended or closed person back in business.
    bind = op.get_bind()
    blocked = bind.execute(
        sa.text("SELECT count(*) FROM users WHERE access_state <> 'active'")
    ).scalar()
    if blocked:
        raise RuntimeError(
            f"{blocked} user(s) are not active; reactivate them before this downgrade"
        )
    op.drop_index("ix_user_access_events_user_created", table_name="user_access_events")
    op.drop_table("user_access_events")
    op.drop_index("ix_users_access_state_not_active", table_name="users")
    op.drop_column("users", "access_changed_by")
    op.drop_column("users", "access_changed_at")
    op.drop_column("users", "access_reason_code")
    op.drop_column("users", "access_state")
    postgresql.ENUM(name="user_access_state_enum").drop(bind, checkfirst=True)
