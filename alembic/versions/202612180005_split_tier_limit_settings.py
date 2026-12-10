"""Split the tier 0 to 2 outbound limit settings into tier 0-1 and tier 2.

Tier table of 2026-12-09 (Adebayo): tiers 0 and 1 send 50k a day, tier 2 keeps
100k per transfer and 200k a day. Until now tiers 0 to 2 shared the
``outbound_limit_per_{tx,day}_tier0_2`` settings.

Data only: an existing ``*_tier0_2`` row (an approved change) becomes the
``*_tier2`` row, because tier 2's values are the ones that stay. Tiers 0 and 1
get no row, so they read the new defaults (50k / 50k) from code. Nothing else
changes; no balance, wallet or approval row is touched. An approval still
pending on an old key fails closed when approved (404 SETTING_UNKNOWN).

Revision ID: 202612180005
Revises: 202612180002
"""

import sqlalchemy as sa

from alembic import op

revision = "202612180005"
down_revision = "202612180002"
branch_labels = None
depends_on = None

_PAIRS = (
    ("outbound_limit_per_tx_tier0_2", "outbound_limit_per_tx_tier2"),
    ("outbound_limit_per_day_tier0_2", "outbound_limit_per_day_tier2"),
)
_NEW_LOW = ("outbound_limit_per_tx_tier0_1", "outbound_limit_per_day_tier0_1")


def _move(src: str, dst: str) -> None:
    bind = op.get_bind()
    params = {"src": src, "dst": dst}
    # A row already under the new key wins; the old one is then dropped.
    bind.execute(
        sa.text(
            "UPDATE app_settings SET key = :dst WHERE key = :src "
            "AND NOT EXISTS (SELECT 1 FROM app_settings WHERE key = :dst)"
        ),
        params,
    )
    bind.execute(sa.text("DELETE FROM app_settings WHERE key = :src"), {"src": src})


def upgrade() -> None:
    for old, new in _PAIRS:
        _move(old, new)


def downgrade() -> None:
    # Tier 2's rows go back under the shared key; tier 0-1 rows have no home in
    # the old scheme and are dropped (the old code would ignore them anyway).
    for old, new in _PAIRS:
        _move(new, old)
    op.get_bind().execute(
        sa.text("DELETE FROM app_settings WHERE key IN :keys").bindparams(
            sa.bindparam("keys", expanding=True)
        ),
        {"keys": list(_NEW_LOW)},
    )
