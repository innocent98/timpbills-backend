"""users: last seen app build, platform and time

Finding (h). Lets us count active users by app build (go/no-go for raising the
minimum build) and target the one-time update notice at users still on an old
build. All three are nullable: NULL build with a fresh last_seen_at means an
active build that sends no X-App-Version header (pre-R1).

Revision ID: 202612110001
Revises: 202612100002
Create Date: 2026-12-11 00:01:00.000000

"""

import sqlalchemy as sa

from alembic import op

revision = "202612110001"
down_revision = "202612100002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("last_seen_app_build", sa.Integer(), nullable=True))
    op.add_column("users", sa.Column("last_seen_app_platform", sa.String(length=16), nullable=True))
    op.add_column("users", sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_users_last_seen_at", "users", ["last_seen_at"])


def downgrade() -> None:
    op.drop_index("ix_users_last_seen_at", table_name="users")
    op.drop_column("users", "last_seen_at")
    op.drop_column("users", "last_seen_app_platform")
    op.drop_column("users", "last_seen_app_build")
