"""Nightly referral sweeper.

Sprint 5b B2. Re-evaluates three classes of deferred referral rows:

* ``pending`` rows older than 1 day where a qualifying tx is attached:
  re-run ``attempt_credit``. Captures the daily-cap-deferred case where
  yesterday's last referral spilled into today's quota.
* ``referee_cap_pending`` rows: try to credit the referee's wallet again.
  Useful after the referee upgrades their KYC tier.
* ``clawback_pending`` rows whose 7-day refund window has settled: if
  the qualifying tx is still ``refunded``, debit both wallets and move
  to ``clawed_back``; otherwise the refund was reversed → revert to
  ``credited``.

Runs once a day via Celery beat. The cadence is intentionally coarse —
each bucket above is naturally a "tomorrow" problem (daily-cap reset, KYC
upgrade, refund-window settle).

Per-row failures don't abort the sweep; they're logged and the next row
proceeds. The pipeline already commits per row, so partial progress is
durable.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import BookPurpose, TransactionStatus, TransactionType, WalletProvider
from app.db.models.referral import Referral, ReferralStatus
from app.db.models.transaction import Transaction
from app.db.models.wallet import Wallet
from app.db.session import SessionLocal
from app.services.anchor_money_service import AnchorMoneyService
from app.services.app_setting_service import AppSettingService
from app.services.referral_service import ReferralCreditOutcome, ReferralService, pay_reward
from app.services.transaction_service import TransactionService
from app.services.wallet_service import (
    InsufficientBalance,
    KycCapExceeded,
    WalletProviderChanged,
    WalletService,
)
from app.workers.celery_app import celery_app

# Minimum age before a pending row is a sweep candidate. The credit
# pipeline already runs at transaction-success time; we only sweep rows
# that have had at least a fresh UTC-day boundary cross since signup so
# the daily-cap counter resets.
_PENDING_MIN_AGE_DAYS = 1


@celery_app.task(name="app.workers.tasks.referral_tasks.sweep_referrals")
def sweep_referrals() -> dict[str, int]:
    """Celery entrypoint. Opens its own DB session and delegates to the
    pure ``sweep_referrals_impl`` so tests can drive the logic directly
    on a test session."""
    db = SessionLocal()
    try:
        return sweep_referrals_impl(db=db)
    finally:
        db.close()


def sweep_referrals_impl(*, db: Session) -> dict[str, int]:
    """Run one sweep pass against the given session. Returns a counter
    dict so the Celery task and tests can both observe what happened."""
    report: dict[str, int] = {
        "pending_swept":          0,
        "credited":               0,
        "voided":                 0,
        "still_pending":          0,
        "referee_retry_credited": 0,
        "referee_retry_capped":   0,
        "clawed_back":            0,
        "clawback_reverted":      0,
        "clawback_deferred":      0,
        "clawback_staged":        0,
    }

    settings_svc = AppSettingService(db=db, ttl_seconds=0)
    wallet_svc = WalletService(db=db)
    referral_svc = ReferralService(
        db=db, wallet_svc=wallet_svc, settings_svc=settings_svc, push=None,
    )

    _sweep_pending(db, referral_svc, report)
    _sweep_referee_cap_pending(db, wallet_svc, settings_svc, report)
    _sweep_clawback_pending(db, wallet_svc, settings_svc, report)

    return report


# ── Pending bucket ──────────────────────────────────────────────────────


def _sweep_pending(
    db: Session,
    svc: ReferralService,
    report: dict[str, int],
) -> None:
    """Re-run attempt_credit on pending rows that already have a qualifying
    tx attached and are at least _PENDING_MIN_AGE_DAYS old. A row without
    a qualifying_tx_id never met the threshold gate — no retry possible."""
    cutoff = datetime.now(UTC) - timedelta(days=_PENDING_MIN_AGE_DAYS)
    rows = (
        db.query(Referral)
        .filter(
            Referral.status == ReferralStatus.pending,
            Referral.qualifying_tx_id.isnot(None),
            Referral.created_at < cutoff,
        )
        .limit(500)
        .all()
    )
    for r in rows:
        report["pending_swept"] += 1
        try:
            result = svc.attempt_credit(
                referee_user_id=r.referee_user_id,
                qualifying_tx_id=r.qualifying_tx_id,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "referral.sweep: pending row %s failed: %s", r.id, exc,
            )
            continue
        if result.outcome is ReferralCreditOutcome.credited:
            report["credited"] += 1
        elif result.outcome in (
            ReferralCreditOutcome.voided_lifetime_cap,
            ReferralCreditOutcome.voided_referrer_cap,
            ReferralCreditOutcome.voided_referrer_inactive,
            ReferralCreditOutcome.voided_self_referral_bank,
        ):
            report["voided"] += 1
        else:
            report["still_pending"] += 1


# ── Referee-cap-pending bucket ─────────────────────────────────────────


def _sweep_referee_cap_pending(
    db: Session,
    wallet_svc: WalletService,
    settings_svc: AppSettingService,
    report: dict[str, int],
) -> None:
    """Retry the referee credit for rows blocked by their KYC cap.
    Referrer was already credited at the original attempt — that step
    isn't repeated."""
    rows = (
        db.query(Referral)
        .filter(Referral.status == ReferralStatus.referee_cap_pending)
        .limit(500)
        .all()
    )
    if not rows:
        return
    reward = settings_svc.get_decimal("REFERRAL_REWARD_REFEREE_NAIRA")
    for r in rows:
        try:
            pay_reward(
                db=db,
                wallet_svc=wallet_svc,
                user_id=r.referee_user_id,
                amount=reward,
                referral_id=r.id,
                role="referee",
            )
        except KycCapExceeded:
            db.rollback()
            report["referee_retry_capped"] += 1
            continue
        except Exception as exc:  # noqa: BLE001
            # Discard anything half staged (a processing reward tx without its
            # outbox row) so the next row's commit can never persist it.
            db.rollback()
            log.warning(
                "referral.sweep: referee retry for %s failed: %s", r.id, exc,
            )
            continue
        # Lock + advance the row state.
        locked = (
            db.query(Referral)
            .filter(Referral.id == r.id)
            .with_for_update()
            .first()
        )
        if locked is None or locked.status is not ReferralStatus.referee_cap_pending:
            # Someone else moved it between the credit and the lock —
            # bail rather than overwrite a more recent transition. Discard our
            # uncommitted staging (pay_reward dedupes per referral side, so a
            # real payment by the other writer is never repeated).
            db.rollback()
            continue
        locked.status = ReferralStatus.credited
        locked.credited_at = datetime.now(UTC)
        db.commit()
        report["referee_retry_credited"] += 1


# ── Clawback-pending bucket ────────────────────────────────────────────


def _sweep_clawback_pending(
    db: Session,
    wallet_svc: WalletService,
    settings_svc: AppSettingService,
    report: dict[str, int],
) -> None:
    """Settle clawback_pending rows whose refund window has passed. If
    the qualifying tx is still refunded → debit both wallets and move
    to clawed_back. Otherwise the refund was reversed → restore to
    credited."""
    window_days = settings_svc.get_int("REFERRAL_CLAWBACK_WINDOW_DAYS", default=7)
    cutoff = datetime.now(UTC) - timedelta(days=window_days)
    rows = (
        db.query(Referral)
        .filter(
            Referral.status == ReferralStatus.clawback_pending,
            Referral.created_at < cutoff,
        )
        .limit(500)
        .all()
    )
    if not rows:
        return
    referrer_reward = settings_svc.get_decimal("REFERRAL_REWARD_REFERRER_NAIRA")
    referee_reward = settings_svc.get_decimal("REFERRAL_REWARD_REFEREE_NAIRA")
    anchor_svc = AnchorMoneyService(db, None, None)  # routing + staging only
    for r in rows:
        if r.qualifying_tx_id is None:
            # Defensive — clawback_pending without a tx is malformed.
            log.warning(
                "referral.sweep: clawback_pending row %s has no qualifying_tx", r.id,
            )
            report["clawback_deferred"] += 1
            continue

        tx = db.query(Transaction).filter(Transaction.id == r.qualifying_tx_id).first()
        if tx is None or tx.status is not TransactionStatus.refunded:
            # Refund was reversed (or tx vanished) — restore to credited.
            locked = (
                db.query(Referral)
                .filter(Referral.id == r.id)
                .with_for_update()
                .first()
            )
            if locked is not None and locked.status is ReferralStatus.clawback_pending:
                locked.status = ReferralStatus.credited
                db.commit()
                report["clawback_reverted"] += 1
            continue

        # Refund stands → claw back both rewards. Anchor sides first (L10): a
        # clawback is a staged user -> Master book transfer that settles
        # asynchronously, so a Paystack side is only debited once every Anchor
        # side is done (never twice across passes). Insufficient balance on
        # either side defers the row (leave in clawback_pending) — we do not
        # create negative balances; the wallet table CHECK constraint forbids it.
        sides = (
            ("referrer", r.referrer_user_id, referrer_reward),
            ("referee", r.referee_user_id, referee_reward),
        )
        anchor_sides = [x for x in sides if anchor_svc.uses_anchor(x[1])]
        legacy_sides = [x for x in sides if not anchor_svc.uses_anchor(x[1])]
        blocked = False
        for role, user_id, amount in anchor_sides:
            state = _clawback_anchor_side(
                db, anchor_svc, referral_id=r.id, user_id=user_id, amount=amount, role=role,
            )
            if state == "staged":
                report["clawback_staged"] += 1
            if state != "done":
                blocked = True
        if blocked:
            report["clawback_deferred"] += 1
            continue

        debited: list[tuple[UUID, Decimal]] = []
        short = False
        for _role, user_id, amount in legacy_sides:
            try:
                # The rail was read before this row lock: a migration may have
                # flipped the wallet to Anchor since. Provider only (a clawback
                # is not blocked by spend_locked).
                wallet_svc.debit(
                    user_id=user_id,
                    amount=amount,
                    expected_provider=WalletProvider.paystack,
                )
            except InsufficientBalance:
                log.warning(
                    "referral.sweep: clawback user %s short on funds — deferring %s",
                    user_id, r.id,
                )
                short = True
                break
            except WalletProviderChanged:
                # Nothing was debited for this side. The next pass routes it
                # through the Anchor clawback (staged user -> Master transfer),
                # so the row waits instead of debiting only the mirror.
                db.rollback()
                log.warning(
                    "referral.sweep: clawback wallet moved to Anchor mid-pass, "
                    "deferring referral=%s",
                    r.id,
                )
                short = True
                break
            debited.append((user_id, amount))
        if short:
            # Anything already debited in this pass is re-credited so the row
            # stays clean for the retry.
            for user_id, amount in debited:
                try:
                    wallet_svc.credit(
                        user_id=user_id,
                        amount=amount,
                        expected_provider=WalletProvider.paystack,
                    )
                except WalletProviderChanged:
                    # The side we debited has since moved to Anchor: a mirror
                    # credit would sit above Anchor. Loud, for ops.
                    db.rollback()
                    log.error(
                        "referral_clawback_recredit_provider_changed referral=%s user=%s "
                        "amount_kobo=%s",
                        r.id, user_id, int(amount * 100),
                    )
            report["clawback_deferred"] += 1
            continue

        locked = (
            db.query(Referral)
            .filter(Referral.id == r.id)
            .with_for_update()
            .first()
        )
        if locked is None or locked.status is not ReferralStatus.clawback_pending:
            continue
        locked.status = ReferralStatus.clawed_back
        locked.clawed_back_at = datetime.now(UTC)
        db.commit()
        report["clawed_back"] += 1



def _find_clawback_tx(
    db: Session, *, user_id: UUID, referral_id: UUID, role: str
) -> Transaction | None:
    """Latest ``reward_clawback`` tx for this referral side, if any."""
    rows = (
        db.query(Transaction)
        .filter(
            Transaction.user_id == user_id,
            Transaction.type == TransactionType.reward_clawback,
        )
        .order_by(Transaction.created_at.asc())
        .all()
    )
    found = None
    for t in rows:
        m = t.meta or {}
        if m.get("referral_id") == str(referral_id) and m.get("role") == role:
            found = t
    return found


def _clawback_anchor_side(
    db: Session,
    anchor_svc: AnchorMoneyService,
    *,
    referral_id: UUID,
    user_id: UUID,
    amount: Decimal,
    role: str,
) -> str:
    """One Anchor-wallet side of a clawback. Returns ``done`` (clawed back),
    ``inflight`` (staged earlier, Anchor has not confirmed yet), ``staged``
    (staged now, committed here so the send is enqueued) or ``short`` (mirror
    balance too low, or the last attempt failed: retried on the next sweep).

    A clawback is ``reward_clawback`` tx + ``stage_debit`` (user -> Master). The
    send takes the per-user money lock (M12), so it never races a purchase.
    Anchor ``INSUFFICIENT_BALANCE`` fails that tx; the next sweep stages a new
    one, exactly like today's ``InsufficientBalance`` deferral."""
    last = _find_clawback_tx(db, user_id=user_id, referral_id=referral_id, role=role)
    if last is not None:
        if last.status is TransactionStatus.success:
            return "done"
        if last.status in (TransactionStatus.pending, TransactionStatus.processing):
            return "inflight"
    wallet = db.query(Wallet).filter(Wallet.user_id == user_id).first()
    if wallet is None or wallet.balance < amount:
        log.warning(
            "referral.sweep: clawback user %s short on funds — deferring %s",
            user_id, referral_id,
        )
        return "short"
    tx_svc = TransactionService(db=db)
    tx = tx_svc.create(
        user_id=user_id,
        type=TransactionType.reward_clawback,
        amount=amount,
        meta={"referral_id": str(referral_id), "role": role},
        commit=False,
    )
    tx_svc.transition(
        tx, to_status=TransactionStatus.processing, reason="referral_clawback", commit=False
    )
    anchor_svc.stage_debit(user_id=user_id, tx=tx, purpose=BookPurpose.clawback, amount=amount)
    db.commit()  # the commit enqueues the send; the outbox sweep is the backstop
    return "staged"
