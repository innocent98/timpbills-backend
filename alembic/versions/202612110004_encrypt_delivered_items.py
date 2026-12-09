"""encrypt delivered_items at rest (data migration)

Seals the redeemable fields (value, pin, url) of every ``delivered_items``
element on ``transactions.meta`` with AES-256-GCM, key-id-prefixed. Idempotent
(already-sealed items are skipped, so a re-run after a crash is safe) and
reversible (downgrade decrypts back to the previous plaintext shape, and aborts
without writing if any item cannot be decrypted).

Needs ``ITEM_ENCRYPTION_KEYS`` / ``ITEM_ACTIVE_KEY_ID`` at migration time outside
dev-like environments; with no key there it raises before changing anything.
An empty database (CI fresh-DB run) needs no key.

Revision ID: 202612110004
Revises: 202612110003
Create Date: 2026-12-11 00:04:00.000000

"""

from alembic import op
from app.services.delivered_items_backfill import backfill

revision = "202612110004"
down_revision = "202612110003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    backfill(op.get_bind(), direction="seal")


def downgrade() -> None:
    backfill(op.get_bind(), direction="unseal")
