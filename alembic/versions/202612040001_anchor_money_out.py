"""anchor money out: book transfer outbox, reward transaction types

Revision ID: 202612040001
Revises: 202612030001
Create Date: 2026-12-04 00:01:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612040001"
down_revision = "202612030001"
branch_labels = None
depends_on = None

_DIRECTION = ("debit", "credit")
_PURPOSE = ("purchase", "refund", "reward", "clawback", "external")
_STATUS = ("queued", "sending", "completed", "failed", "late_completed")

_ENUMS = (
    ("book_direction_enum", _DIRECTION),
    ("book_purpose_enum", _PURPOSE),
    ("book_status_enum", _STATUS),
)


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"

    if is_pg:
        # ADD VALUE cannot run inside a transaction block on older Postgres,
        # so run it in autocommit.
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'reward'")
            op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'reward_clawback'")
        for name, values in _ENUMS:
            postgresql.ENUM(*values, name=name, create_type=True).create(bind, checkfirst=True)

    def col_type(name, values):
        if is_pg:
            return postgresql.ENUM(*values, name=name, create_type=False)
        return sa.String()

    op.create_table(
        "anchor_book_transfers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "transaction_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("direction", col_type("book_direction_enum", _DIRECTION), nullable=False),
        sa.Column("purpose", col_type("book_purpose_enum", _PURPOSE), nullable=False),
        sa.Column("status", col_type("book_status_enum", _STATUS), nullable=False),
        sa.Column("amount_kobo", sa.BigInteger(), nullable=False),
        sa.Column("base_reference", sa.String(64), nullable=False),
        sa.Column("last_attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("anchor_transfer_id", sa.String(), nullable=True),
        sa.Column("failure_reason", sa.String(60), nullable=True),
        sa.Column("last_error", sa.String(120), nullable=True),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("alerted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("base_reference", name="uq_anchor_book_transfers_base_reference"),
        sa.UniqueConstraint(
            "anchor_transfer_id", name="uq_anchor_book_transfers_anchor_transfer_id"
        ),
        sa.UniqueConstraint("transaction_id", "direction", name="uq_book_transfer_tx_direction"),
        sa.CheckConstraint("amount_kobo > 0", name="ck_book_transfer_amount_positive"),
    )
    op.create_index("ix_anchor_book_transfers_user_id", "anchor_book_transfers", ["user_id"])
    op.create_index(
        "ix_book_transfer_status_next", "anchor_book_transfers", ["status", "next_attempt_at"]
    )


def downgrade() -> None:
    bind = op.get_bind()
    op.drop_index("ix_book_transfer_status_next", table_name="anchor_book_transfers")
    op.drop_index("ix_anchor_book_transfers_user_id", table_name="anchor_book_transfers")
    op.drop_table("anchor_book_transfers")
    if bind.dialect.name == "postgresql":
        for name, values in _ENUMS:
            postgresql.ENUM(*values, name=name).drop(bind, checkfirst=True)
    # Postgres cannot drop enum values: 'reward' and 'reward_clawback' stay on
    # tx_type_enum. Harmless once the app code is rolled back.
