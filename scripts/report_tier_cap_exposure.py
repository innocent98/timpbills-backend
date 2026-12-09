"""Counts only: who the 2026-12-09 tier table affects (tiers 0 and 1 capped at
200k; tier 1 was 300k). Prints NO names, ids, phone numbers or exact balances.

Read only. Run where the database is (staging or production):

    poetry run python scripts/report_tier_cap_exposure.py

Lines printed:
  tier1_wallets                       wallets of active tier 1 users
  tier1_above_200k                    of those, balance above 200,000.00. They keep it; spending
                                      locks at their next bank or P2P credit, refund, or when a
                                      balance move to Anchor completes (the move re-applies the
                                      cap). Only a KYC upgrade clears that lock today
  tier1_above_200k_band_200k_250k     ... above 200k up to 250k
  tier1_above_200k_band_250k_300k     ... above 250k up to 300k
  tier1_above_300k                    ... above 300k (already over the old cap)
  tier1_already_spend_locked_over_cap tier 1 wallets locked for being over the cap today
  tier1_paystack_above_200k           tier 1 wallets still on Paystack above 200k: locked when
                                      their balance move to Anchor completes
  tier0_above_200k                    tier 0 wallets above the new cap (expected 0)
  old_setting_rows                    stored *_tier0_2 limit settings (migration moves them to tier 2)
  old_setting_rows_below_50k          of those, a value below 50,000: ops had set tiers 0 to 2 lower
                                      than the new tier 0-1 default, which the migration does not keep
  pending_approvals_on_old_keys       limit changes waiting for approval on a *_tier0_2 key
"""

from __future__ import annotations

import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

NEW_CAP = Decimal("200000.00")
OLD_KEYS = ("outbound_limit_per_tx_tier0_2", "outbound_limit_per_day_tier0_2")
KEYS = (
    "tier1_wallets",
    "tier1_above_200k",
    "tier1_above_200k_band_200k_250k",
    "tier1_above_200k_band_250k_300k",
    "tier1_above_300k",
    "tier1_already_spend_locked_over_cap",
    "tier1_paystack_above_200k",
    "tier0_above_200k",
    "old_setting_rows",
    "old_setting_rows_below_50k",
    "pending_approvals_on_old_keys",
)


def _below(raw: str, limit: Decimal) -> bool:
    try:
        return Decimal(raw) < limit
    except InvalidOperation:  # a hand-edited bad value: the reader ignores it too
        return False


def counts(db) -> dict[str, int]:
    from sqlalchemy import and_, func

    from app.db.models._enums import WalletProvider
    from app.db.models.admin_approval import AdminApproval
    from app.db.models.app_setting import AppSetting
    from app.db.models.user import KycLevel, User
    from app.db.models.wallet import SpendLockReason, Wallet

    def n(*conds) -> int:
        return (
            db.query(func.count(Wallet.id))
            .join(User, User.id == Wallet.user_id)
            .filter(User.anonymized_at.is_(None), *conds)
            .scalar()
        )

    t1 = User.kyc_level == KycLevel.tier_1
    out = {
        "tier1_wallets": n(t1),
        "tier1_above_200k": n(t1, Wallet.balance > NEW_CAP),
        "tier1_above_200k_band_200k_250k": n(
            t1, and_(Wallet.balance > NEW_CAP, Wallet.balance <= Decimal("250000.00"))
        ),
        "tier1_above_200k_band_250k_300k": n(
            t1, and_(Wallet.balance > Decimal("250000.00"), Wallet.balance <= Decimal("300000.00"))
        ),
        "tier1_above_300k": n(t1, Wallet.balance > Decimal("300000.00")),
        "tier1_already_spend_locked_over_cap": n(
            t1,
            Wallet.spend_locked.is_(True),
            Wallet.spend_locked_reason == SpendLockReason.over_cap,
        ),
        "tier1_paystack_above_200k": n(
            t1, Wallet.provider == WalletProvider.paystack, Wallet.balance > NEW_CAP
        ),
        "tier0_above_200k": n(User.kyc_level == KycLevel.tier_0, Wallet.balance > NEW_CAP),
        "old_setting_rows": db.query(func.count())
        .select_from(AppSetting)
        .filter(AppSetting.key.in_(OLD_KEYS))
        .scalar(),
    }
    old_values = db.query(AppSetting.value).filter(AppSetting.key.in_(OLD_KEYS)).all()
    out["old_setting_rows_below_50k"] = sum(1 for (v,) in old_values if _below(v, Decimal("50000")))
    pending = db.query(AdminApproval).filter(
        AdminApproval.status == "pending", AdminApproval.action_type == "setting.change"
    )
    out["pending_approvals_on_old_keys"] = sum(
        1 for a in pending if (a.payload or {}).get("key") in OLD_KEYS
    )
    return out


def main() -> int:
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        c = counts(db)
    finally:
        db.close()
    for key in KEYS:
        print(f"{key}: {c[key]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
