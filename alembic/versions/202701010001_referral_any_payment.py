"""a friend qualifies for a referral by any payment of 1,000 naira or more

Revision ID: 202701010001
Revises: 202612310001
Create Date: 2027-01-01 00:01:00.000000

Before this, only a bill counted. ``both`` keeps bills and adds money sent to
someone else (to another Timpbills user, or to a bank account not in the user's
own name); the transfer floor drops from 5,000 to the same 1,000 as bills. A
transfer to the referrer still does not count, and a transfer reward arrives
after ``REFERRAL_TRANSFER_SETTLE_HOURS`` (24 by default).

Neither key is editable in the admin console, so the rows are set here.
"""

from alembic import op

revision = "202701010001"
down_revision = "202612310001"
branch_labels = None
depends_on = None

_SET = """
INSERT INTO app_settings (key, value, created_at, updated_at)
VALUES
    ('REFERRAL_TRIGGER', 'both', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP),
    ('REFERRAL_MIN_TRANSFER_AMOUNT_NAIRA', '1000', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
"""


def upgrade() -> None:
    op.execute(_SET)


def downgrade() -> None:
    # Without the rows the code defaults apply again: bills only, 5,000.
    op.execute(
        "DELETE FROM app_settings "
        "WHERE key IN ('REFERRAL_TRIGGER', 'REFERRAL_MIN_TRANSFER_AMOUNT_NAIRA')"
    )
