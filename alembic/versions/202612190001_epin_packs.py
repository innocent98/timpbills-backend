"""epin_packs: sealed ePIN pack images

Revision ID: 202612190001
Revises: 202612180005
Create Date: 2026-12-19 00:01:00.000000

"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "202612190001"
down_revision = "202612180005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "epin_packs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "transaction_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("idx", sa.Integer(), nullable=False),
        sa.Column("sogo_pack_id", sa.String(64), nullable=False),
        sa.Column("network", sa.String(16), nullable=False),
        sa.Column("denomination", sa.Integer(), nullable=False),
        sa.Column("content_type", sa.String(32), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("transaction_id", "idx", name="uq_epin_packs_tx_idx"),
        sa.UniqueConstraint("transaction_id", "sogo_pack_id", name="uq_epin_packs_tx_pack"),
    )
    op.create_index("ix_epin_packs_transaction_id", "epin_packs", ["transaction_id"])


def downgrade() -> None:
    op.drop_index("ix_epin_packs_transaction_id", table_name="epin_packs")
    op.drop_table("epin_packs")
