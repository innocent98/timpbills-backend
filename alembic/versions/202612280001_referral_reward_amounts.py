"""referrals keep the amount each side was paid

Revision ID: 202612280001
Revises: 202612260002
Create Date: 2026-12-28 00:01:00.000000

Referral rewards become admin editable. Without the paid amount on the row, a
later change would reprice a clawback, the lifetime cap and "earned so far".
Existing paid rows are filled with the values in force now: they have never been
changed (there was no admin path), so these are what was paid.
"""

import sqlalchemy as sa

from alembic import op

revision = "202612280001"
down_revision = "202612260002"
branch_labels = None
depends_on = None

# A friend still waiting on their wallet limit keeps the amount promised, so
# ``referee_cap_pending`` rows are filled too.
_BACKFILL_REFERRER = """
UPDATE referrals SET referrer_reward_amount = COALESCE(
    (SELECT CAST(value AS NUMERIC(14, 2)) FROM app_settings
     WHERE key = 'REFERRAL_REWARD_REFERRER_NAIRA'), 100
) WHERE status IN ('credited', 'referee_cap_pending', 'clawback_pending', 'clawed_back')
"""

_BACKFILL_REFEREE = """
UPDATE referrals SET referee_reward_amount = COALESCE(
    (SELECT CAST(value AS NUMERIC(14, 2)) FROM app_settings
     WHERE key = 'REFERRAL_REWARD_REFEREE_NAIRA'), 50
) WHERE status IN ('credited', 'referee_cap_pending', 'clawback_pending', 'clawed_back')
"""


# The old code pays 3:3000,5:5000,10:15000 when this key is missing. An empty
# row means "no bonuses" to old and new code alike, so a rollback stays safe.
_NO_BONUSES = """
INSERT INTO app_settings (key, value, created_at, updated_at)
VALUES ('EARN_REFERRAL_MILESTONES', '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
ON CONFLICT (key) DO NOTHING
"""


def upgrade() -> None:
    op.add_column("referrals", sa.Column("referrer_reward_amount", sa.Numeric(14, 2)))
    op.add_column("referrals", sa.Column("referee_reward_amount", sa.Numeric(14, 2)))
    op.execute(_BACKFILL_REFERRER)
    op.execute(_BACKFILL_REFEREE)
    op.execute(_NO_BONUSES)


def downgrade() -> None:
    # The empty bonus row stays on purpose: removing it would restore the gifts.
    op.drop_column("referrals", "referee_reward_amount")
    op.drop_column("referrals", "referrer_reward_amount")
