"""webhook_events: unique per (provider, provider_event_id), not globally

Paystack and VTPass store raw event ids, so a Paystack id equal to a VTPass id
would make the second webhook look like a replay and be dropped. The old global
unique index is replaced by a plain index (lookups by id still use it) plus a
per-provider unique constraint. The new rule is strictly looser, so no existing
data can violate it.

Revision ID: 202612110003
Revises: 202612110001
Create Date: 2026-12-11 00:03:00.000000

"""

import sqlalchemy as sa

from alembic import op

revision = "202612110003"
down_revision = "202612110002"
branch_labels = None
depends_on = None

_INDEX = "ix_webhook_events_provider_event_id"
_UNIQUE = "uq_webhook_events_provider_event_id"


def upgrade() -> None:
    op.create_unique_constraint(_UNIQUE, "webhook_events", ["provider", "provider_event_id"])
    op.drop_index(_INDEX, table_name="webhook_events")
    op.create_index(_INDEX, "webhook_events", ["provider_event_id"], unique=False)


def downgrade() -> None:
    dupes = op.get_bind().execute(
        sa.text(
            "SELECT provider_event_id FROM webhook_events"
            " GROUP BY provider_event_id HAVING count(*) > 1 LIMIT 1"
        )
    ).first()
    if dupes is not None:
        raise RuntimeError(
            "cannot restore the global unique index: two providers share an event id "
            "(delete or re-key the duplicate rows first)"
        )
    op.drop_index(_INDEX, table_name="webhook_events")
    op.create_index(_INDEX, "webhook_events", ["provider_event_id"], unique=True)
    op.drop_constraint(_UNIQUE, "webhook_events", type_="unique")
