"""SUPERSEDED by scripts/migrate_wallets_to_anchor.py (phase 7).

That script moves EVERY active user, including wallets with money or a live
Paystack DVA, by book transfer from Master; this one only flips zero-balance,
DVA-free wallets and leaves the rest. Do not run both. Kept for history.

Backfill wallets.provider = anchor for users whose Anchor account is already active.

Same rule as the flip in AnchorAccountService (L6): the wallet moves to Anchor
only when its balance is zero and the user has no active Paystack DVA. Dry run
by default; ``--apply`` writes. Prints counts only, never ids or amounts.

    poetry run python scripts/backfill_wallet_provider.py            # dry run
    poetry run python scripts/backfill_wallet_provider.py --apply
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models._enums import DVA_BLOCKING_STATUSES, WalletProvider  # noqa: E402
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus  # noqa: E402
from app.db.models.virtual_account import VirtualAccount  # noqa: E402
from app.db.models.wallet import Wallet  # noqa: E402


def backfill(db: Session, *, apply: bool) -> dict[str, int]:
    counts = {"already_anchor": 0, "eligible": 0, "skipped_balance": 0, "skipped_dva": 0}
    active_dva = select(VirtualAccount.user_id).where(
        VirtualAccount.status.in_(DVA_BLOCKING_STATUSES)
    )
    rows = (
        db.query(Wallet)
        .join(AnchorAccount, AnchorAccount.user_id == Wallet.user_id)
        .filter(AnchorAccount.status == AnchorAccountStatus.active)
        .with_for_update(of=Wallet)
        .all()
    )
    dva_users = {r[0] for r in db.execute(active_dva).all()}
    for wallet in rows:
        if wallet.provider is WalletProvider.anchor:
            counts["already_anchor"] += 1
        elif wallet.balance != 0:
            counts["skipped_balance"] += 1
        elif wallet.user_id in dva_users:
            counts["skipped_dva"] += 1
        else:
            counts["eligible"] += 1
            if apply:
                wallet.provider = WalletProvider.anchor
    if apply:
        db.commit()
    else:
        db.rollback()
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    args = parser.parse_args()
    from app.db.session import SessionLocal

    with SessionLocal() as db:
        counts = backfill(db, apply=args.apply)
    mode = "APPLIED" if args.apply else "DRY RUN"
    print(mode, " ".join(f"{k}={v}" for k, v in counts.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
