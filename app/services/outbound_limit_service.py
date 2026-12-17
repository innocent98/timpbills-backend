"""Shared outbound money limits (N1, N2, L9).

One per-transfer cap and one daily total per user, enforced server side from
the ledger: the daily total is the sum of the user's transactions of the
``COUNTED_TYPES`` in an open or successful status since local midnight
(Africa/Lagos). Phase 6 appends ``bank_transfer`` to ``COUNTED_TYPES``;
betting funding counts (cash-out route, N4); other bills and gift cards never do. Callers invoke ``check`` INSIDE the sender's
money lock so two simultaneous sends cannot both pass.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.services.anchor_money_errors import LimitExceeded
from app.services.app_setting_service import AppSettingService
from app.services.recall_reference import not_return
from app.services.setting_bounds import read_bounded_decimal

_LAGOS = ZoneInfo("Africa/Lagos")

MIN_TRANSFER = Decimal("100.00")

# (per transfer, per day), N1. These are the DEFAULTS: the live values are read
# from ``app_settings`` (keys below, changed through the approval flow) and fall
# back to these when no row exists.
#
# Tier table decided by Adebayo on 2026-12-09 ("max daily trans for tier 0/1
# should be 50k ... tier 2 should be 200k/500k, and tier 3 should be
# 5m/unlimited"). Tiers 0 and 1 send 50k per transfer because a single transfer
# can never exceed the daily total. Balance caps live in ``wallet_service``.
_TIER_0_1 = (Decimal("50000.00"), Decimal("50000.00"))
_TIER_2 = (Decimal("100000.00"), Decimal("200000.00"))
_TIER_3 = (Decimal("5000000.00"), Decimal("5000000.00"))
TIER_LIMITS: dict[KycLevel, tuple[Decimal, Decimal]] = {
    KycLevel.tier_0: _TIER_0_1,
    KycLevel.tier_1: _TIER_0_1,
    KycLevel.tier_2: _TIER_2,
    KycLevel.tier_3: _TIER_3,
}
# Setting keys per tier, (per transfer, per day). Tiers 0 and 1 share one pair.
_TIER_0_1_KEYS = ("outbound_limit_per_tx_tier0_1", "outbound_limit_per_day_tier0_1")
TIER_KEYS: dict[KycLevel, tuple[str, str]] = {
    KycLevel.tier_0: _TIER_0_1_KEYS,
    KycLevel.tier_1: _TIER_0_1_KEYS,
    KycLevel.tier_2: ("outbound_limit_per_tx_tier2", "outbound_limit_per_day_tier2"),
    KycLevel.tier_3: ("outbound_limit_per_tx_tier3", "outbound_limit_per_day_tier3"),
}

COUNTED_TYPES: tuple[TransactionType, ...] = (
    TransactionType.p2p_sent,
    TransactionType.bank_transfer,
    TransactionType.betting_funding,
    # Adding money to a virtual card is money leaving the wallet (decision C8).
    # Moving it back (card_unfunding) uses no limit.
    TransactionType.card_funding,
)
COUNTED_STATUSES = (
    TransactionStatus.pending,
    TransactionStatus.processing,
    TransactionStatus.success,
)


class OutboundLimitService:
    def __init__(self, db: Session, *, now: Callable[[], datetime] | None = None) -> None:
        self._db = db
        self._now = now or (lambda: datetime.now(UTC))
        self._settings = AppSettingService(db=db, ttl_seconds=60)

    def limits_for(self, user: User) -> tuple[Decimal, Decimal]:
        """(per transfer, per day) for the user's tier."""
        return self.limits_for_level(user.kyc_level)

    def limits_for_level(self, level: KycLevel) -> tuple[Decimal, Decimal]:
        """(per transfer, per day) for a tier, from settings (cached 60 s per
        service instance) with the defaults above as fallback. Unknown tiers get
        the strictest pair."""
        default = TIER_LIMITS.get(level, _TIER_0_1)
        keys = TIER_KEYS.get(level, _TIER_0_1_KEYS)
        per_tx, per_day = (
            read_bounded_decimal(
                self._settings, key, default=fallback, lo=Decimal("1000"), hi=Decimal("20000000")
            )
            for key, fallback in zip(keys, default, strict=True)
        )
        return per_tx, per_day

    def day_start(self) -> datetime:
        """Local midnight (Africa/Lagos) of today, as an aware UTC datetime."""
        now = self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        local = now.astimezone(_LAGOS)
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        return midnight.astimezone(UTC)

    def spent_today(self, user_id) -> Decimal:
        total = (
            self._db.query(func.coalesce(func.sum(Transaction.amount), 0))
            .filter(
                Transaction.user_id == user_id,
                Transaction.type.in_(COUNTED_TYPES),
                Transaction.status.in_(COUNTED_STATUSES),
                Transaction.created_at >= self.day_start(),
                # A forced reversal is not a payment the customer chose (AML Task 9).
                not_return(Transaction.reference),
            )
            .scalar()
        )
        return Decimal(total or 0)

    def remaining_today(self, user: User) -> Decimal:
        _per_tx, daily = self.limits_for(user)
        return max(daily - self.spent_today(user.id), Decimal("0.00"))

    def check(self, user: User, amount: Decimal) -> None:
        """Raise ``LimitExceeded`` when ``amount`` is over the per-transfer cap
        or would take today's total over the daily cap."""
        amount = Decimal(amount)
        per_tx, daily = self.limits_for(user)
        if amount > per_tx:
            raise LimitExceeded("per_transaction", limit=per_tx)
        spent = self.spent_today(user.id)
        if spent + amount > daily:
            raise LimitExceeded("daily", limit=daily, remaining=max(daily - spent, Decimal("0.00")))
