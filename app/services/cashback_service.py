# mypy: disable-error-code="arg-type,assignment,no-any-return,var-annotated,call-overload"
# (legacy untyped Column models: every attribute reads as Column[...] without a plugin)
"""Cashback on bills (plan section 8.3, step C2).

Cashback for one successful bill::

    min(rule rate x bill value, max_commission_share x commission VTPass paid)

then clipped by the rule's daily and monthly caps (shared by its cap group).

* The bill value is what the provider delivered, our own fee excluded (a partial
  delivery counts only the delivered part).
* The commission is the one C1 stored on the bill (``meta.provider_commission``).
  A bill without a stored commission pays nothing: we never guess a rate.
* Caps count the user's accrued and moved cashback (never void) for the same cap
  group on the bill's Lagos day, and in its Lagos month.

``quote`` is pure arithmetic. ``CashbackService.compute`` reads the rule and the
user's usage and calls it. ``CashbackService.accrue`` writes one ``earnings`` row,
idempotent on the bill reference, under the user's wallet row lock so two bills
finishing at once cannot both slip under a cap. No money moves here: the pot is
paid out only when the user moves it (C3).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.earning import (
    CashbackMode,
    CashbackRule,
    Earning,
    EarningKind,
    EarningStatus,
)
from app.db.models.transaction import Transaction
from app.services.wallet_service import WalletService

_LAGOS = ZoneInfo("Africa/Lagos")
_KOBO = Decimal("0.01")
_ZERO = Decimal("0")

# Bill type to cashback rule. Everything else (education, Showmax, gift cards,
# betting, ePIN, international airtime, transfers) is not eligible.
_SERVICE_BY_TYPE: dict[TransactionType, str] = {
    TransactionType.airtime: "airtime",
    TransactionType.data: "data",
    TransactionType.electricity: "electricity",
    TransactionType.cable: "cable",
}


class Outcome:
    """Why a quote came out as it did. Stable strings, logged and stored."""

    paid = "paid"
    capped = "capped"  # paid, but a cap cut it down
    not_eligible = "not_eligible"  # service never earns cashback
    rule_off = "rule_off"  # rule missing or disabled
    below_min = "below_min"  # bill value under the rule minimum
    no_commission = "no_commission"
    cap_reached = "cap_reached"  # caps already used up: nothing left


@dataclass(frozen=True, slots=True)
class CashbackQuote:
    amount: Decimal
    outcome: str
    service_key: str | None = None
    bill_value: Decimal = _ZERO
    rate_amount: Decimal = _ZERO  # rule rate applied to the bill value
    commission: Decimal | None = None  # what VTPass paid us on this bill
    commission_cap: Decimal = _ZERO  # max_commission_share x commission

    def detail(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "bill_value": str(self.bill_value),
            "rate_amount": str(self.rate_amount),
            "commission": None if self.commission is None else str(self.commission),
            "commission_cap": str(self.commission_cap),
        }


# ── Pure helpers ─────────────────────────────────────────────────────────


def service_key_for(tx: Transaction) -> str | None:
    """The cashback rule this bill falls under, or None when not eligible."""
    key = _SERVICE_BY_TYPE.get(tx.type)
    if key == "cable" and (tx.meta or {}).get("service_id") == "showmax":
        return None
    return key


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def bill_value(tx: Transaction) -> Decimal:
    """What the provider delivered, our own fee excluded."""
    meta = tx.meta or {}
    if meta.get("partial_delivery"):
        delivered = _decimal(meta.get("delivered_amount_ngn"))
        if delivered is not None:
            return max(delivered, _ZERO)
    return max(Decimal(tx.amount) - Decimal(tx.fee or 0), _ZERO)


def stored_commission(tx: Transaction) -> Decimal | None:
    """The commission C1 stored on the bill, or None when absent or unreadable."""
    pc = (tx.meta or {}).get("provider_commission")
    if not isinstance(pc, dict):
        return None
    amount = _decimal(pc.get("computed_amount"))
    if amount is None or amount <= 0:
        return None
    return amount


def lagos_day(moment: datetime | None) -> str:
    moment = moment or datetime.now(UTC)
    if moment.tzinfo is None:  # SQLite hands back naive UTC
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(_LAGOS).date().isoformat()


def _round(d: Decimal) -> Decimal:
    return d.quantize(_KOBO, rounding=ROUND_DOWN)


def quote(
    *,
    service_key: str | None,
    rule: CashbackRule | None,
    value: Decimal,
    commission: Decimal | None,
    used_day: Decimal = _ZERO,
    used_month: Decimal = _ZERO,
    group_caps: tuple[Decimal | None, Decimal | None] | None = None,
) -> CashbackQuote:
    """Pure: the cashback for one bill given its rule and the caps already used."""
    if service_key is None:
        return CashbackQuote(_ZERO, Outcome.not_eligible)
    if rule is None or not rule.enabled:
        return CashbackQuote(_ZERO, Outcome.rule_off, service_key, value)
    if value <= 0 or value < Decimal(rule.min_amount or 0):
        return CashbackQuote(_ZERO, Outcome.below_min, service_key, value)
    rate = Decimal(rule.rate)
    if rule.mode == CashbackMode.flat.value:
        rate_amount = rate
    else:
        rate_amount = value * rate / Decimal("100")
    rate_amount = _round(rate_amount)
    if commission is None:
        return CashbackQuote(_ZERO, Outcome.no_commission, service_key, value, rate_amount)
    commission_cap = _round(commission * Decimal(rule.max_commission_share))
    amount = min(rate_amount, commission_cap)

    daily_cap, monthly_cap = group_caps or (rule.daily_cap, rule.monthly_cap)
    room = None
    if daily_cap is not None:
        room = Decimal(daily_cap) - used_day
    if monthly_cap is not None:
        month_room = Decimal(monthly_cap) - used_month
        room = month_room if room is None else min(room, month_room)
    outcome = Outcome.paid
    if room is not None and amount > room:
        amount = max(room, _ZERO)
        outcome = Outcome.capped
    amount = _round(amount)
    if amount <= 0:
        outcome = Outcome.cap_reached if outcome == Outcome.capped else Outcome.no_commission
    return CashbackQuote(
        amount if amount > 0 else _ZERO,
        outcome,
        service_key,
        value,
        rate_amount,
        commission,
        commission_cap,
    )


def tightest_caps(rules: list[CashbackRule]) -> tuple[Decimal | None, Decimal | None]:
    """Pure: the smallest daily and monthly cap set on any of ``rules``."""
    daily = [Decimal(r.daily_cap) for r in rules if r.daily_cap is not None]
    monthly = [Decimal(r.monthly_cap) for r in rules if r.monthly_cap is not None]
    return (min(daily) if daily else None, min(monthly) if monthly else None)


# ── Service ──────────────────────────────────────────────────────────────


class CashbackService:
    def __init__(self, db: Session, wallet_svc: WalletService | None = None) -> None:
        self._db = db
        self._wallet = wallet_svc or WalletService(db=db)

    def rule_for(self, service_key: str | None) -> CashbackRule | None:
        if service_key is None:
            return None
        return self._db.get(CashbackRule, service_key)

    def _used(self, *, user_id: Any, cap_group: str, day: str) -> tuple[Decimal, Decimal]:
        """Cashback already earned (accrued or moved) in this cap group on
        ``day`` and in its month."""

        def total(*conds: Any) -> Decimal:
            q = self._db.query(func.coalesce(func.sum(Earning.amount), 0)).filter(
                Earning.user_id == user_id,
                Earning.kind == EarningKind.cashback.value,
                Earning.cap_group == cap_group,
                Earning.status != EarningStatus.void.value,
                *conds,
            )
            return Decimal(str(q.scalar() or 0))

        month = day[:7]
        used_day = total(Earning.lagos_day == day)
        used_month = total(Earning.lagos_day >= f"{month}-01", Earning.lagos_day <= f"{month}-31")
        return used_day, used_month

    def group_caps(self, cap_group: str) -> tuple[Decimal | None, Decimal | None]:
        """The tightest daily and monthly cap among the rules of a cap group, so
        a group's limit never depends on which of its services was bought."""
        return tightest_caps(
            self._db.query(CashbackRule).filter(CashbackRule.cap_group == cap_group).all()
        )

    def compute(self, tx: Transaction) -> CashbackQuote:
        """The cashback this bill would earn now. Reads only, writes nothing.

        Caps count by the bill's purchase day in Lagos (``tx.created_at``), not
        the day it finished: a bill bought at 23:59 and confirmed after
        midnight uses the earlier day's cap."""
        key = service_key_for(tx)
        rule = self.rule_for(key)
        used_day = used_month = _ZERO
        caps = None
        if rule is not None and rule.enabled:
            used_day, used_month = self._used(
                user_id=tx.user_id, cap_group=rule.cap_group, day=lagos_day(tx.created_at)
            )
            caps = self.group_caps(rule.cap_group)
        return quote(
            service_key=key,
            rule=rule,
            value=bill_value(tx),
            commission=stored_commission(tx),
            used_day=used_day,
            used_month=used_month,
            group_caps=caps,
        )

    def _existing(self, tx: Transaction) -> Earning | None:
        return (
            self._db.query(Earning)
            .filter(
                Earning.user_id == tx.user_id,
                Earning.kind == EarningKind.cashback.value,
                Earning.source_reference == tx.reference,
                Earning.period_key == "",
            )
            .first()
        )

    def _reversed(self, tx: Transaction) -> bool:
        """A refund row exists for this bill and it is not the shortfall of a
        partial delivery (that one is refunded before success and the cashback
        counts only the delivered part)."""
        if (tx.meta or {}).get("partial_delivery"):
            return False
        for r in self._db.query(Transaction).filter(
            Transaction.user_id == tx.user_id, Transaction.type == TransactionType.refund
        ):
            if (r.meta or {}).get("original_reference") == tx.reference:
                return True
        return False

    def accrue(self, tx: Transaction) -> Earning | None:
        """Put this bill's cashback into the user's Earn pot. Idempotent.

        Returns the earning row when the bill earned cashback (new or already
        there), else None. A bill that earns nothing still gets one ``void`` row
        of amount 0 with the outcome as ``void_reason``: it marks the bill as
        checked, so the retry sweep never re-quotes it. Commits on its own. Must
        run after the bill's success has committed: it takes the wallet row lock
        to serialise cap checks per user, the same lock the refund path holds."""
        if not settings.CASHBACK_ENABLED:
            return None
        if tx.status != TransactionStatus.success or service_key_for(tx) is None:
            return None
        existing = self._existing(tx)
        if existing is not None:
            return _earned(existing)

        self._wallet.lock_wallets([tx.user_id])
        existing = self._existing(tx)  # a concurrent accrue may have won the lock
        if existing is not None:
            self._db.commit()
            return _earned(existing)
        if self._reversed(tx):
            # Checked under the lock the refund path takes, so a refund cannot
            # commit between this check and the insert.
            q = CashbackQuote(_ZERO, "bill_refunded", service_key_for(tx), bill_value(tx))
        else:
            q = self.compute(tx)
        rule = self.rule_for(q.service_key)
        paid = q.amount > 0
        row = Earning(
            user_id=tx.user_id,
            kind=EarningKind.cashback.value,
            amount=q.amount if paid else _ZERO,
            status=EarningStatus.accrued.value if paid else EarningStatus.void.value,
            void_reason=None if paid else q.outcome,
            source_reference=tx.reference,
            period_key="",
            service_key=q.service_key,
            cap_group=rule.cap_group if rule is not None else None,
            lagos_day=lagos_day(tx.created_at),
            detail=q.detail(),
        )
        try:
            with self._db.begin_nested():
                self._db.add(row)
        except IntegrityError:
            # The unique key caught a duplicate the lock should already have
            # stopped; the row that won is the answer.
            self._db.commit()
            existing = self._existing(tx)
            return _earned(existing) if existing is not None else None
        self._db.commit()
        log.info(
            "cashback: tx=%s service=%s amount=%s outcome=%s",
            tx.reference,
            q.service_key,
            q.amount,
            q.outcome,
        )
        return row if paid else None


def _earned(row: Earning) -> Earning | None:
    """The row when it is (or was) real cashback; None for a void marker."""
    return None if row.status == EarningStatus.void.value and not row.amount else row
