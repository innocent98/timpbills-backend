"""What the signed-in user may move and hold at their KYC tier.

Read-only. The numbers come from the same sources the money paths enforce:
``OutboundLimitService.limits_for_level`` (per transfer and per day, including
any change approved in ``app_settings``) and the wallet balance cap
(``wallet_service.balance_cap_for``). Nothing here is a second copy of a limit.
The wallet's stored ``balance_cap`` column is NOT used: it is refreshed only
when a credit lands, so it can lag a tier upgrade.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from app.db.models.user import KycLevel, User
from app.services.outbound_limit_service import (
    _LAGOS,
    MIN_TRANSFER,
    OutboundLimitService,
)
from app.services.wallet_service import balance_cap_for

# What the user does to reach each tier, in the app's words. Steps follow the
# KYC flow in ``kyc_service`` (BVN to tier 2, NIN to tier 3, both with the
# selfie liveness and face match) and ``auth_service`` (phone OTP to tier 1).
REQUIREMENTS: dict[KycLevel, list[str]] = {
    KycLevel.tier_1: ["Phone number"],
    KycLevel.tier_2: ["BVN", "Selfie"],
    KycLevel.tier_3: ["NIN", "Selfie"],
}

_ORDER = [KycLevel.tier_0, KycLevel.tier_1, KycLevel.tier_2, KycLevel.tier_3]


def _money(v: Decimal) -> str:
    return str(Decimal(v).quantize(Decimal("0.01")))


def _tier_row(level: KycLevel, limits: OutboundLimitService) -> dict:
    per_tx, daily = limits.limits_for_level(level)
    cap = balance_cap_for(level)
    return {
        "tier": level.numeric,
        "tier_name": f"Tier {level.numeric}",
        "single_transaction": _money(per_tx),
        "daily": _money(daily),
        "wallet_balance_max": None if cap is None else _money(cap),
        "requirements": REQUIREMENTS.get(level, []),
    }


class AccountLimitsService:
    def __init__(self, db: Session, *, now: datetime | None = None) -> None:
        self._db = db
        self._now = now

    def _resets_at(self) -> datetime:
        now = self._now or datetime.now(UTC)
        local = now.astimezone(_LAGOS)
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        return (midnight + timedelta(days=1)).astimezone(UTC)

    def describe(self, user: User) -> dict:
        limits = OutboundLimitService(self._db, now=(lambda: self._now) if self._now else None)
        row = _tier_row(user.kyc_level, limits)
        used = limits.spent_today(user.id)
        daily = Decimal(row["daily"])
        i = _ORDER.index(user.kyc_level)
        nxt = _tier_row(_ORDER[i + 1], limits) if i + 1 < len(_ORDER) else None
        return {
            "currency": "NGN",
            "tier": row["tier"],
            "tier_name": row["tier_name"],
            "min_transaction": _money(MIN_TRANSFER),
            "single_transaction": row["single_transaction"],
            "daily": row["daily"],
            "daily_used": _money(used),
            "daily_remaining": _money(max(daily - used, Decimal("0.00"))),
            "daily_resets_at": self._resets_at().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "wallet_balance_max": row["wallet_balance_max"],
            "next_tier": nxt,
            "tiers": [_tier_row(t, limits) | {"current": t is user.kyc_level} for t in _ORDER],
        }
