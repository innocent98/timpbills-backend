"""biometric_login_key_id

Revision ID: 202611270001
Revises: 202610310100
Create Date: 2026-11-27 00:01:00.000000

"""

import uuid
from datetime import UTC, datetime

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "202611270001"
down_revision = "202610310100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("biometric_keys", sa.Column("key_id", sa.UUID(), nullable=True))
    op.add_column(
        "biometric_keys",
        sa.Column("enrolled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "biometric_keys",
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
    )

    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, updated_at, created_at FROM biometric_keys")).fetchall()
    now = datetime.now(UTC)
    for row_id, updated_at, created_at in rows:
        bind.execute(
            sa.text(
                "UPDATE biometric_keys SET key_id = :key_id, enrolled_at = :enrolled_at "
                "WHERE id = :id"
            ),
            {
                "key_id": uuid.uuid4(),
                "enrolled_at": updated_at or created_at or now,
                "id": row_id,
            },
        )

    op.alter_column("biometric_keys", "key_id", nullable=False)
    op.alter_column("biometric_keys", "enrolled_at", nullable=False)
    op.create_index("ix_biometric_keys_key_id", "biometric_keys", ["key_id"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_biometric_keys_key_id", table_name="biometric_keys")
    op.drop_column("biometric_keys", "last_login_at")
    op.drop_column("biometric_keys", "enrolled_at")
    op.drop_column("biometric_keys", "key_id")
