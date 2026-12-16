"""notification_logs: delivery report columns + provider_reference index

PR 3b. Termii delivery reports arrive keyed by message_id, which we store in
``provider_reference``. ``delivery_status`` / ``delivered_at`` hold the carrier
outcome so ``status = sent`` (provider accepted) can be told apart from the
handset actually getting the SMS. Both new columns are nullable; existing rows
simply have no report.

Revision ID: 202612110002
Revises: 202612110001
Create Date: 2026-12-11 00:02:00.000000

"""

import sqlalchemy as sa

from alembic import op

revision = "202612110002"
down_revision = "202612110001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "notification_logs", sa.Column("delivery_status", sa.String(length=32), nullable=True)
    )
    op.add_column(
        "notification_logs", sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_index(
        "ix_notification_logs_provider_reference", "notification_logs", ["provider_reference"]
    )


def downgrade() -> None:
    op.drop_index("ix_notification_logs_provider_reference", table_name="notification_logs")
    op.drop_column("notification_logs", "delivered_at")
    op.drop_column("notification_logs", "delivery_status")
