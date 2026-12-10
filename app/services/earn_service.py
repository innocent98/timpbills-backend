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
  mirror is credited when Anchor confirms. An Anchor credit is retried until
  it lands (``_reschedule_credit``), so a move never fails once committed.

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

from sqlalchemy import Numeric, cast, func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import (
    BookPurpose,
    SpendLockReason,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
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
# Failed Anchor clawback attempts per earning before the sweep stops retrying
# and raises an ops alert instead (Opus review of the checked clawback).
MAX_CLAWBACK_FAILURES = 3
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
            "by_bucket": {k: f"{v:.2f}" for k, v in by_bucket.items()},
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

    # sweep: missed accruals -----------------------------------------------

    def reaccrue_missed(self, days: int = 3, limit: int = 500) -> int:
        """Accrue cashback for recent successful bills the hook missed (a lock
        timeout or a database fault after the bill committed). Every checked
        bill has an earnings row (a zero ``void`` marker when it earned
        nothing), so only truly missed bills are candidates, oldest first."""
        if not settings.CASHBACK_ENABLED:
            return 0
        since = datetime.now(UTC) - timedelta(days=days)
        checked = (
            self._db.query(Earning.id)
            .filter(
                Earning.user_id == Transaction.user_id,
                Earning.kind == EarningKind.cashback.value,
                Earning.source_reference == Transaction.reference,
            )
            .exists()
        )
        candidates = (
            self._db.query(Transaction)
            .filter(
                Transaction.type.in_(_CASHBACK_TYPES),
                Transaction.status == TransactionStatus.success,
                Transaction.created_at >= since,
                ~checked,
            )
            .order_by(Transaction.created_at.asc())
            .limit(limit)
            .all()
        )
        svc = CashbackService(self._db, self._wallet)
        made = 0
        for tx in candidates:
            try:
                if svc.accrue(tx) is not None:
                    made += 1
            except Exception as exc:  # noqa: BLE001
                self._db.rollback()
                log.warning("earn: re-accrue failed tx=%s err=%s", tx.reference, type(exc).__name__)
        return made

    # sweep: clawbacks -----------------------------------------------------

    def process_clawbacks(self) -> dict[str, int]:
        """Every pending clawback, oldest first. Ids only are loaded (pending
        clawbacks are rare), so rows deferred as short never crowd out newer
        ones."""
        report = {"done": 0, "staged": 0, "inflight": 0, "short": 0, "waiting": 0, "stuck": 0}
        ids = [
            i
            for (i,) in self._db.query(Earning.id)
            .filter(
                Earning.status == EarningStatus.moved.value,
                Earning.clawback_status == ClawbackStatus.pending.value,
            )
            .order_by(Earning.created_at.asc())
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

    def _clawback_txs(self, user_id: UUID, earning_id: UUID) -> list[Transaction]:
        """This earning's ``reward_clawback`` attempts, oldest first (filtered in
        SQL on ``meta.earning_id``, so a long reward history costs nothing)."""
        return (
            self._db.query(Transaction)
            .filter(
                Transaction.user_id == user_id,
                Transaction.type == TransactionType.reward_clawback,
                Transaction.meta["earning_id"].as_string() == str(earning_id),
            )
            .order_by(Transaction.created_at.asc())
            .all()
        )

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
        moved_tx = self._db.get(Transaction, row.moved_tx_id) if row.moved_tx_id else None
        if moved_tx is None or moved_tx.status is not TransactionStatus.success:
            # The move has not landed yet (Anchor still sending): never take
            # back cashback the wallet has not received.
            self._db.rollback()
            return "waiting"
        spend_lock = (
            self._db.query(Wallet.spend_locked_reason).filter(Wallet.user_id == user_id).scalar()
        )
        if spend_lock == SpendLockReason.migrating:
            # Mid balance migration the migration credit is not on Anchor yet,
            # but the mirror already counts it: a clawback now would fail at
            # Anchor. Wait for the migration to finish.
            self._db.rollback()
            return "waiting"
        attempts = self._clawback_txs(user_id, earning_id)
        last = attempts[-1] if attempts else None
        if last is not None:
            if last.status is TransactionStatus.success:
                row.clawback_status = ClawbackStatus.done.value
                row.clawback_tx_id = last.id
                self._db.commit()
                return "done"
            if last.status in (TransactionStatus.pending, TransactionStatus.processing):
                self._db.rollback()
                return "inflight"
        failed = sum(1 for t in attempts if t.status is TransactionStatus.failed)
        if failed >= MAX_CLAWBACK_FAILURES:
            # Anchor refused it again and again (its balance is below our
            # mirror): stop making a new attempt every hour and call ops.
            self._db.rollback()
            log.error(
                "ops_alert kind=earn_clawback_stuck earning=%s failed_attempts=%s",
                earning_id,
                failed,
            )
            return "stuck"
        # A CHECKED debit, not a forced one: taking cashback back can wait, so it
        # never reaches money on hold, set aside in a pocket, or already promised
        # to Anchor. Short of free money it waits for the next sweep (C3 plan:
        # never a negative balance, never a dip into pockets).
        on_anchor = anchor.uses_anchor(user_id)
        free = (
            anchor.spendable_now(user_id)
            if on_anchor
            else self._wallet.available_balance(user_id=user_id)
        )
        if free < amount:
            self._db.rollback()
            log.warning(
                "earn: clawback short of free funds (holds, pockets or in flight), "
                "deferring earning=%s",
                earning_id,
            )
            return "short"
        meta = {"earning_id": str(earning_id), "title": CLAWBACK_TITLE, "kind": "cashback"}
        tx = self._tx.create(
            user_id=user_id,
            type=TransactionType.reward_clawback,
            amount=amount,
            meta=meta,
            commit=False,
        )
        if on_anchor:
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
                respect_holds=True,  # checked under the row lock: holds and pockets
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
        in_month = (
            Transaction.created_at >= start,
            Transaction.created_at < end,
            Transaction.status == TransactionStatus.success,
        )
        # Commission summed in SQL from C1's stored figure (JSON on SQLite,
        # JSONB on Postgres); bills without it add nothing.
        commission_expr = func.sum(
            cast(Transaction.meta["provider_commission"]["computed_amount"].as_string(), Numeric)
        )
        commission = Decimal(
            str(
                self._db.query(func.coalesce(commission_expr, 0))
                .filter(*in_month, Transaction.type.in_(_CASHBACK_TYPES))
                .scalar()
                or 0
            )
        )
        # Referral rewards paid straight to the wallet by the referral service
        # (Earn moves are also reward rows; they carry no referral_id).
        referral_paid = Decimal(
            str(
                self._db.query(func.coalesce(func.sum(Transaction.amount), 0))
                .filter(
                    *in_month,
                    Transaction.type == TransactionType.reward,
                    Transaction.meta["referral_id"].as_string().isnot(None),
                )
                .scalar()
                or 0
            )
        )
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
