"""anchor wallet migration: bookkeeping table and new purposes

Revision ID: 202612100001
Revises: 202612090001
Create Date: 2026-12-10 00:01:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612100001"
down_revision = "202612090001"
branch_labels = None
depends_on = None

_STATUS = ("staged", "completed", "retrying", "needs_ops")


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"

    if is_pg:
        # ADD VALUE cannot run inside a transaction block on older Postgres,
        # so run it in autocommit.
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE book_purpose_enum ADD VALUE IF NOT EXISTS 'migration'")
            op.execute("ALTER TYPE book_purpose_enum ADD VALUE IF NOT EXISTS 'dva_forward'")
            op.execute("ALTER TYPE spend_lock_reason_enum ADD VALUE IF NOT EXISTS 'migrating'")
        postgresql.ENUM(*_STATUS, name="migration_status_enum", create_type=True).create(
            bind, checkfirst=True
        )
        status_t = postgresql.ENUM(*_STATUS, name="migration_status_enum", create_type=False)
    else:
        status_t = sa.String()

    uuid_t = postgresql.UUID(as_uuid=True)

    op.create_table(
        "anchor_wallet_migrations",
        sa.Column("id", uuid_t, primary_key=True),
        sa.Column(
            "user_id",
            uuid_t,
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column("amount_kobo", sa.BigInteger(), nullable=False),
        sa.Column(
            "book_transfer_id",
            uuid_t,
            sa.ForeignKey("anchor_book_transfers.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("status", status_t, nullable=False, server_default="staged"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("amount_kobo >= 0", name="ck_wallet_migration_amount_non_negative"),
    )
    op.create_index(
        "ix_wallet_migration_status_created",
        "anchor_wallet_migrations",
        ["status", "created_at"],
    )
    op.create_table(
        "anchor_notice_sends",
        sa.Column("id", uuid_t, primary_key=True),
        sa.Column(
            "user_id",
            uuid_t,
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("period", sa.String(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "kind", "period", name="uq_anchor_notice_user_kind_period"),
    )
    op.create_index("ix_anchor_notice_kind_period", "anchor_notice_sends", ["kind", "period"])
    op.add_column("anchor_accounts", sa.Column("bvn_source", sa.String(), nullable=True))
    op.add_column(
        "anchor_accounts",
        sa.Column("l5_reentries", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    op.drop_column("anchor_accounts", "l5_reentries")
    op.drop_column("anchor_accounts", "bvn_source")
    op.drop_index("ix_anchor_notice_kind_period", table_name="anchor_notice_sends")
    op.drop_table("anchor_notice_sends")
    op.drop_index("ix_wallet_migration_status_created", table_name="anchor_wallet_migrations")
    op.drop_table("anchor_wallet_migrations")
    if bind.dialect.name == "postgresql":
        postgresql.ENUM(name="migration_status_enum").drop(bind, checkfirst=True)
    # The added book_purpose_enum ('migration', 'dva_forward') and
    # spend_lock_reason_enum ('migrating') values are left in place: Postgres
    # cannot drop an enum value, and unused values are harmless.
