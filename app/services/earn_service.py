# mypy: disable-error-code="arg-type,assignment,no-any-return,var-annotated,call-overload"
# (legacy untyped Column models: every attribute reads as Column[...] without a plugin)
"""Earn pot: move to balance, removal on refund, clawback, budget alarms (C3).

Plan section 8.4. Money leaves the Earn pot in exactly one way: the user moves
it. ``move`` locks the wallet row, then the user's accrued earnings, pays their
sum as ONE ``reward`` transaction and marks every row ``moved`` in the same
commit, so a row is paid once or not at all.

* Paystack wallet: a direct wallet credit, the reward tx is ``success`` at once.
* Anchor wallet: the reward tx is ``processing`` with a staged Master -> user
  book transfer, exactly as referral rewards are paid (``pay_reward``). The
  mirror is credited when Anchor confirms. If Anchor fails it, the sweep puts
  the rows back in the pot (``revert_failed_moves``).

A bill refunded after its cashback accrued: the row is voided. Refunded after the
cashback was moved: the row is marked ``clawback_status=pending`` and the sweep
takes it back from the wallet with a ``reward_clawback`` transaction, deferred
while the balance is short (never a negative balance), like referral clawbacks.

Lock order everywhere: the wallet row first, then earnings rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import BookPurpose, TransactionStatus, TransactionType, WalletProvider
from app.db.models.earning import ClawbackStatus, Earning, EarningKind, EarningStatus
from app.db.models.transaction import Transaction
from app.db.models.wallet import Wallet
from app.services.anchor_money_service import AnchorMoneyService
from app.services.cashback_service import CashbackService
from app.services.transaction_service import TransactionService
from app.services.wallet_service import (
    InsufficientBalance,
    KycCapExceeded,
    WalletProviderChanged,
    WalletService,
)

_LAGOS = ZoneInfo("Africa/Lagos")
_ZERO = Decimal("0")
MOVE_KIND = "earnings_move"
MOVE_TITLE = "Earnings moved to balance"
CLAWBACK_TITLE = "Cashback reversed"

# What the Earn header shows: cashback, referral, and everything else as bonus.
BUCKET_BY_KIND = {
    EarningKind.cashback.value: "cashback",
    EarningKind.referral.value: "referral",
    EarningKind.milestone.value: "bonus",
    EarningKind.task.value: "bonus",
}
MARKETING_KINDS = (EarningKind.referral.value, EarningKind.milestone.value, EarningKind.task.value)
_CASHBACK_TYPES = (
    TransactionType.airtime,
    TransactionType.data,
    TransactionType.electricity,
    TransactionType.cable,
)


class NothingToMove(Exception):
    """The pot is empty."""


class MoveRetry(Exception):
    """The wallet changed rail under us twice; the caller may retry."""


@dataclass(frozen=True, slots=True)
class MoveResult:
    tx: Transaction
    amount: Decimal
    count: int
    by_bucket: dict[str, Decimal]


def _buckets(rows: list[Earning]) -> dict[str, Decimal]:
    out = {"cashback": _ZERO, "referral": _ZERO, "bonus": _ZERO}
    for r in rows:
        out[BUCKET_BY_KIND[r.kind]] += Decimal(r.amount)
    return out


def lagos_month_bounds(today: date | None = None) -> tuple[str, datetime, datetime]:
    """``(YYYY-MM, start_utc, end_utc)`` of the Lagos month holding ``today``."""
    today = today or datetime.now(_LAGOS).date()
    first = today.replace(day=1)
    nxt = (first + timedelta(days=32)).replace(day=1)
    start = datetime.combine(first, time(), tzinfo=_LAGOS).astimezone(UTC)
    end = datetime.combine(nxt, time(), tzinfo=_LAGOS).astimezone(UTC)
    return first.strftime("%Y-%m"), start, end


# ── refunds ──────────────────────────────────────────────────────────────


def on_bill_refunded(db: Session, original_tx: Transaction) -> None:
    """Take the cashback of a refunded bill out of the user's earnings. Called by
    the refund router when a refund row is first created, inside its transaction
    and under its wallet lock. Flushes only; the router commits.

    A partial-delivery refund is created before the bill succeeds, so there is
    no cashback row yet and this is a no-op; the cashback then accrues on the
    delivered part only."""
    row = (
        db.query(Earning)
        .filter(
            Earning.user_id == original_tx.user_id,
            Earning.kind == EarningKind.cashback.value,
            Earning.source_reference == original_tx.reference,
            Earning.period_key == "",
        )
        .with_for_update()
        .first()
    )
    if row is None:
        return
    if row.status == EarningStatus.accrued.value:
        row.status = EarningStatus.void.value
        row.void_reason = "bill_refunded"
    elif row.status == EarningStatus.moved.value and row.clawback_status is None:
        row.clawback_status = ClawbackStatus.pending.value
        row.void_reason = "bill_refunded_after_move"
    else:
        return
    db.flush()
    log.info(
        "earn: cashback removed on refund tx=%s earning=%s status=%s clawback=%s",
        original_tx.reference,
        row.id,
        row.status,
        row.clawback_status,
    )


# ── service ──────────────────────────────────────────────────────────────


class EarnService:
    def __init__(self, db: Session, wallet_svc: WalletService | None = None) -> None:
        self._db = db
        self._wallet = wallet_svc or WalletService(db=db)
        self._tx = TransactionService(db=db)

    def pot(self, user_id: UUID) -> dict[str, Decimal]:
        """Accrued (movable) totals by header bucket, plus ``total``."""
        rows = (
            self._db.query(Earning.kind, func.coalesce(func.sum(Earning.amount), 0))
            .filter(Earning.user_id == user_id, Earning.status == EarningStatus.accrued.value)
            .group_by(Earning.kind)
            .all()
        )
        out = {"cashback": _ZERO, "referral": _ZERO, "bonus": _ZERO}
        for kind, amount in rows:
            out[BUCKET_BY_KIND[kind]] += Decimal(str(amount))
        out["total"] = sum(out.values(), _ZERO)
        return out

    # move -----------------------------------------------------------------

    def move(self, user_id: UUID) -> MoveResult:
        """Pay every accrued earning out as one reward transaction. Commits.

        Raises ``NothingToMove`` (empty pot), ``KycCapExceeded`` (the wallet
        would pass its KYC cap; nothing moves) or ``MoveRetry``."""
        for _ in range(2):
            try:
                return self._move_once(user_id)
            except WalletProviderChanged:
                # A balance migration flipped the rail between our read and the
                # wallet lock. Nothing was written; route again.
                self._db.rollback()
        raise MoveRetry()

    def _move_once(self, user_id: UUID) -> MoveResult:
        anchor = AnchorMoneyService(self._db, None, None)  # routing + staging only
        self._wallet.lock_wallets([user_id])
        rows = (
            self._db.query(Earning)
            .filter(Earning.user_id == user_id, Earning.status == EarningStatus.accrued.value)
            .order_by(Earning.created_at.asc())
            .with_for_update()
            .all()
        )
        total = sum((Decimal(r.amount) for r in rows), _ZERO)
        if not rows or total <= 0:
            self._db.rollback()
            raise NothingToMove()
        by_bucket = _buckets(rows)
        meta: dict[str, Any] = {
            "kind": MOVE_KIND,
            "title": MOVE_TITLE,
            "count": len(rows),
            "by_bucket": {k: str(v) for k, v in by_bucket.items()},
        }
        on_anchor = anchor.uses_anchor(user_id)
        if on_anchor:
            headroom = self._wallet.projected_cap_headroom(user_id)
            if headroom is not None and total > headroom:
                self._db.rollback()
                raise KycCapExceeded("earnings move would exceed the wallet cap")
        tx = self._tx.create(
            user_id=user_id, type=TransactionType.reward, amount=total, meta=meta, commit=False
        )
        if on_anchor:
            self._tx.transition(
                tx, to_status=TransactionStatus.processing, reason=MOVE_KIND, commit=False
            )
            anchor.stage_credit(user_id=user_id, tx=tx, purpose=BookPurpose.reward, amount=total)
        else:
            try:
                self._wallet.credit(
                    user_id=user_id,
                    amount=total,
                    commit=False,
                    expected_provider=WalletProvider.paystack,
                )
            except KycCapExceeded:
                self._db.rollback()
                raise
            self._tx.transition(
                tx, to_status=TransactionStatus.success, reason=MOVE_KIND, commit=False
            )
        now = datetime.now(UTC)
        for r in rows:
            r.status = EarningStatus.moved.value
            r.moved_at = now
            r.moved_tx_id = tx.id
        self._db.commit()  # one commit: rows moved, tx, credit or staged transfer
        log.info(
            "earn: moved user=%s tx=%s amount=%s rows=%s rail=%s",
            user_id,
            tx.reference,
            total,
            len(rows),
            "anchor" if on_anchor else "paystack",
        )
        return MoveResult(tx=tx, amount=total, count=len(rows), by_bucket=by_bucket)

    # sweep: failed moves --------------------------------------------------

    def revert_failed_moves(self, limit: int = 500) -> int:
        """Put rows back in the pot when their move transaction failed (Anchor
        refused the credit). The money never reached the wallet."""
        failed_ids = [
            tx_id
            for (tx_id,) in self._db.query(Earning.moved_tx_id)
            .join(Transaction, Transaction.id == Earning.moved_tx_id)
            .filter(
                Earning.status == EarningStatus.moved.value,
                Transaction.status == TransactionStatus.failed,
            )
            .distinct()
            .limit(limit)
            .all()
        ]
        reverted = 0
        for tx_id in failed_ids:
            tx = self._db.get(Transaction, tx_id)
            if tx is None:
                continue
            self._wallet.lock_wallets([tx.user_id])
            rows = (
                self._db.query(Earning)
                .filter(Earning.moved_tx_id == tx_id, Earning.status == EarningStatus.moved.value)
                .with_for_update()
                .all()
            )
            for r in rows:
                r.status = EarningStatus.accrued.value
                r.moved_at = None
                r.moved_tx_id = None
                if r.clawback_status == ClawbackStatus.pending.value:
                    # Refunded meanwhile: it never reached the wallet, so void it.
                    r.status = EarningStatus.void.value
                    r.clawback_status = None
                    r.void_reason = "bill_refunded"
            self._db.commit()
            reverted += len(rows)
            log.warning(
                "earn: move failed, rows back in pot tx=%s rows=%s", tx.reference, len(rows)
            )
        return reverted

    # sweep: missed accruals -----------------------------------------------

    def reaccrue_missed(self, days: int = 3, limit: int = 500) -> int:
        """Accrue cashback for recent successful bills the hook missed (a lock
        timeout or a database fault after the bill committed). ``accrue`` is
        idempotent, so a bill that earned nothing is simply re-quoted."""
        if not settings.CASHBACK_ENABLED:
            return 0
        since = datetime.now(UTC) - timedelta(days=days)
        have = (
            self._db.query(Earning.source_reference)
            .filter(Earning.kind == EarningKind.cashback.value)
            .subquery()
        )
        candidates = (
            self._db.query(Transaction)
            .filter(
                Transaction.type.in_(_CASHBACK_TYPES),
                Transaction.status == TransactionStatus.success,
                Transaction.created_at >= since,
                ~Transaction.reference.in_(self._db.query(have.c.source_reference)),
            )
            .limit(limit)
            .all()
        )
        svc = CashbackService(self._db, self._wallet)
        made = 0
        for tx in candidates:
            if "provider_commission" not in (tx.meta or {}):
                continue  # pays nothing; skip the lock
            try:
                if svc.accrue(tx) is not None:
                    made += 1
            except Exception as exc:  # noqa: BLE001
                self._db.rollback()
                log.warning("earn: re-accrue failed tx=%s err=%s", tx.reference, type(exc).__name__)
        return made

    # sweep: clawbacks -----------------------------------------------------

    def process_clawbacks(self, limit: int = 500) -> dict[str, int]:
        report = {"done": 0, "staged": 0, "inflight": 0, "short": 0}
        ids = [
            i
            for (i,) in self._db.query(Earning.id)
            .filter(
                Earning.status == EarningStatus.moved.value,
                Earning.clawback_status == ClawbackStatus.pending.value,
            )
            .limit(limit)
            .all()
        ]
        anchor = AnchorMoneyService(self._db, None, None)
        for earning_id in ids:
            try:
                state = self._clawback_one(anchor, earning_id)
            except Exception as exc:  # noqa: BLE001
                self._db.rollback()
                log.warning(
                    "earn: clawback failed earning=%s err=%s", earning_id, type(exc).__name__
                )
                continue
            report[state] = report.get(state, 0) + 1
        return report

    def _find_clawback_tx(self, user_id: UUID, earning_id: UUID) -> Transaction | None:
        found = None
        for t in (
            self._db.query(Transaction)
            .filter(
                Transaction.user_id == user_id,
                Transaction.type == TransactionType.reward_clawback,
            )
            .order_by(Transaction.created_at.asc())
            .all()
        ):
            if (t.meta or {}).get("earning_id") == str(earning_id):
                found = t
        return found

    def _clawback_one(self, anchor: AnchorMoneyService, earning_id: UUID) -> str:
        row = self._db.get(Earning, earning_id)
        if row is None:
            return "done"
        user_id, amount = row.user_id, Decimal(row.amount)
        self._wallet.lock_wallets([user_id])
        row = self._db.query(Earning).filter(Earning.id == earning_id).with_for_update().first()
        if row is None or row.clawback_status != ClawbackStatus.pending.value:
            self._db.rollback()
            return "done"
        last = self._find_clawback_tx(user_id, earning_id)
        if last is not None:
            if last.status is TransactionStatus.success:
                row.clawback_status = ClawbackStatus.done.value
                row.clawback_tx_id = last.id
                self._db.commit()
                return "done"
            if last.status in (TransactionStatus.pending, TransactionStatus.processing):
                self._db.rollback()
                return "inflight"
        wallet = self._db.query(Wallet).filter(Wallet.user_id == user_id).first()
        if wallet is None or Decimal(wallet.balance) < amount:
            self._db.rollback()
            log.warning("earn: clawback short on funds, deferring earning=%s", earning_id)
            return "short"
        meta = {"earning_id": str(earning_id), "title": CLAWBACK_TITLE, "kind": "cashback"}
        tx = self._tx.create(
            user_id=user_id,
            type=TransactionType.reward_clawback,
            amount=amount,
            meta=meta,
            commit=False,
        )
        if anchor.uses_anchor(user_id):
            self._tx.transition(
                tx, to_status=TransactionStatus.processing, reason="earn_clawback", commit=False
            )
            anchor.stage_debit(user_id=user_id, tx=tx, purpose=BookPurpose.clawback, amount=amount)
            self._db.commit()  # enqueues the send; the next sweep marks it done
            return "staged"
        try:
            self._wallet.debit(
                user_id=user_id,
                amount=amount,
                commit=False,
                expected_provider=WalletProvider.paystack,
            )
        except (InsufficientBalance, WalletProviderChanged):
            self._db.rollback()
            return "short"
        self._tx.transition(
            tx, to_status=TransactionStatus.success, reason="earn_clawback", commit=False
        )
        row.clawback_status = ClawbackStatus.done.value
        row.clawback_tx_id = tx.id
        self._db.commit()
        return "done"

    # month summary and alarms -------------------------------------------

    def month_summary(self, today: date | None = None) -> dict[str, Any]:
        """Cashback given against commission earned, and marketing money against
        its budget, for the current Lagos month. Feeds the admin overview and
        the alarms."""
        month, start, end = lagos_month_bounds(today)

        def earned(*conds: Any) -> Decimal:
            q = self._db.query(func.coalesce(func.sum(Earning.amount), 0)).filter(
                Earning.status != EarningStatus.void.value, *conds
            )
            return Decimal(str(q.scalar() or 0))

        cashback_given = earned(
            Earning.kind == EarningKind.cashback.value,
            Earning.lagos_day >= f"{month}-01",
            Earning.lagos_day <= f"{month}-31",
        )
        cashback_moved = earned(
            Earning.kind == EarningKind.cashback.value,
            Earning.status == EarningStatus.moved.value,
            Earning.lagos_day >= f"{month}-01",
            Earning.lagos_day <= f"{month}-31",
        )
        marketing_earned = earned(
            Earning.kind.in_(MARKETING_KINDS),
            Earning.created_at >= start,
            Earning.created_at < end,
        )
        # Referral rewards paid straight to the wallet by the referral service.
        referral_paid = _ZERO
        commission = _ZERO
        for t in (
            self._db.query(Transaction)
            .filter(
                Transaction.created_at >= start,
                Transaction.created_at < end,
                Transaction.status == TransactionStatus.success,
                Transaction.type.in_((TransactionType.reward, *_CASHBACK_TYPES)),
            )
            .all()
        ):
            meta = t.meta or {}
            if t.type is TransactionType.reward:
                if meta.get("referral_id"):
                    referral_paid += Decimal(t.amount)
                continue
            pc = meta.get("provider_commission")
            if isinstance(pc, dict):
                try:
                    commission += Decimal(str(pc.get("computed_amount") or 0))
                except ArithmeticError:
                    continue
        share = Decimal(str(settings.EARN_CASHBACK_ALARM_SHARE))
        budget = Decimal(str(settings.EARN_MARKETING_BUDGET_MONTHLY_NGN))
        marketing = marketing_earned + referral_paid
        alarms = []
        if cashback_given > commission * share:
            alarms.append("cashback_over_commission_share")
        if marketing > budget:
            alarms.append("marketing_over_budget")
        return {
            "month": month,
            "cashback_given_ngn": f"{cashback_given:.2f}",
            "cashback_moved_ngn": f"{cashback_moved:.2f}",
            "commission_earned_ngn": f"{commission:.2f}",
            "cashback_share_of_commission": (
                float(round(cashback_given / commission, 4)) if commission > 0 else None
            ),
            "cashback_alarm_share": float(share),
            "marketing_paid_ngn": f"{marketing:.2f}",
            "marketing_budget_ngn": f"{budget:.2f}",
            "alarms": alarms,
        }

    def check_alarms(self) -> list[str]:
        """Log an ops alert (Sentry picks up ERROR) for each alarm raised."""
        summary = self.month_summary()
        for kind in summary["alarms"]:
            log.error(
                "ops_alert kind=earn_%s month=%s cashback=%s commission=%s marketing=%s budget=%s",
                kind,
                summary["month"],
                summary["cashback_given_ngn"],
                summary["commission_earned_ngn"],
                summary["marketing_paid_ngn"],
                summary["marketing_budget_ngn"],
            )
        return summary["alarms"]
