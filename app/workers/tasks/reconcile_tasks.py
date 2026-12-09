"""Reconcile pending payments by polling Paystack verify.

Runs every 2 minutes via Celery beat. Catches transactions where the
webhook didn't arrive (network blip, Paystack outage). Races safely
against the webhook handler: before mutating a Payment row, both paths
re-fetch with SELECT FOR UPDATE and no-op if status is no longer pending.

Sprint 3 B12: a companion `reconcile_pending_bills` task uses VTPass
requery() to finalize bill txs where the vtpass webhook went missing.
Same 2-minute cadence, same S2C-8 domain-exception taxonomy (defer on
KycCapExceeded / InsufficientBalance, log-and-continue on transient
provider errors, refund on permanent failure via apply_provider_result).
"""
import asyncio
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import ColumnElement, cast, func, nulls_first, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import (
    TransactionStatus,
    TransactionType,
    VirtualAccountStatus,
    WalletProvider,
)
from app.db.models.payment import Payment, PaymentStatus
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.virtual_account import VirtualAccount
from app.db.session import SessionLocal
from app.integrations.paystack.factory import select_paystack_client
from app.integrations.vtpass.base import (
    ProviderPermanentFailure,
    ProviderTemporaryFailure,
)
from app.integrations.vtpass.client import REQUERY_NOT_FOUND_CODE
from app.integrations.vtpass.factory import select_vtpass_client
from app.integrations.vtpass.schemas import BillDeliveryStatus
from app.services.anchor_money_service import AnchorMoneyService
from app.services.bill_service import REFUNDABLE_ON_FAILURE, BillService
from app.services.card_funding_guard import (
    flag_card_funding_on_anchor,
    is_card_funding_on_anchor,
)
from app.services.notification_service import (
    NotificationEvent,
    build_dva_context,
)
from app.services.ops_alerts import OpsAlertKind, flag_tx_for_ops
from app.services.refund_router import credit_refund
from app.services.transaction_service import TransactionService
from app.services.wallet_service import (
    InsufficientBalance,
    KycCapExceeded,
    OverCapPolicy,
    WalletProviderChanged,
    WalletService,
)
from app.workers.celery_app import celery_app
from app.workers.tasks.notification_tasks import dispatch_delay

# Tx states that are already final — the webhook handler beat us to it,
# or ops manually resolved. Skip them rather than InvalidStateTransition.
_TX_FINAL_STATES = {
    TransactionStatus.success,
    TransactionStatus.failed,
    TransactionStatus.refund_pending,
    TransactionStatus.refunded,
    TransactionStatus.refund_failed,
}


# Lifted to app.services.bill_service (S3C-M10) — imported above.
# Local alias keeps existing call sites terse without a rename.
_REFUNDABLE_ON_FAILURE = REFUNDABLE_ON_FAILURE


@celery_app.task(name="app.workers.tasks.reconcile_tasks.reconcile_pending_payments")
def reconcile_pending_payments() -> dict:
    """Query payments in PENDING for >30s and verify with Paystack."""
    return asyncio.run(_reconcile())


async def _reconcile() -> dict:
    db = SessionLocal()
    try:
        now = datetime.now(UTC)
        cutoff = now - timedelta(seconds=30)
        # Anything still pending older than this is an abandoned checkout the
        # user never completed: stop polling Paystack and close it out.
        abandon_cutoff = now - timedelta(hours=settings.PAYMENT_ABANDON_AFTER_HOURS)
        pending = (
            db.query(Payment, Transaction)
            .join(Transaction, Transaction.id == Payment.transaction_id)
            .filter(
                Payment.status == PaymentStatus.pending,
                Payment.created_at < cutoff,
                Transaction.status.in_([
                    TransactionStatus.pending, TransactionStatus.processing
                ]),
            )
            .limit(50)
            .all()
        )
        if not pending:
            return {"checked": 0, "settled": 0, "deferred": 0, "abandoned": 0}

        client = select_paystack_client()
        wallet_svc = WalletService(db=db)
        tx_svc = TransactionService(db=db)
        settled = 0
        deferred = 0
        abandoned = 0
        for payment, tx in pending:
            # Over-age abandon sweep: a still-pending payment past the abandon
            # horizon is a checkout the user never finished. Close it out
            # terminally WITHOUT calling Paystack verify — the whole point is
            # to stop the unbounded re-poll. Same _claim_payment race guard +
            # tx_svc.transition pattern as the verify-driven branches below.
            # created_at is a DateTime(timezone=True) column; normalise to
            # UTC-aware defensively since some drivers (e.g. SQLite) hand back
            # naive datetimes, which can't be compared to abandon_cutoff.
            created_at = payment.created_at
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)
            if created_at < abandon_cutoff:
                if _claim_payment(db, payment.id, PaymentStatus.failed):
                    tx_svc.transition(
                        tx, to_status=TransactionStatus.failed,
                        reason="reconcile.abandoned",
                    )
                    # Refund only outbound tx types, reusing the same
                    # idempotency guard as the verify.failed branch so a
                    # webhook that already refunded isn't double-credited.
                    if tx.type in _REFUNDABLE_ON_FAILURE:
                        credit_refund(
                            db,
                            original_tx=tx,
                            amount=tx.amount,
                            reason="reconcile.abandoned",
                            tx_svc=tx_svc,
                            wallet_svc=wallet_svc,
                        )
                    abandoned += 1
                continue
            try:
                v = await client.verify(reference=payment.provider_reference)
            except (httpx.HTTPError, TimeoutError) as exc:
                # Transient network issues — retry on the next tick.
                # (S3C-H2) Previously this was bare `except Exception`,
                # which swallowed programming errors (AttributeError
                # from a bad Paystack SDK upgrade, KeyError from a
                # response-shape change, 401 from a rotated key) as if
                # they were transient blips. Those deserve to propagate
                # so Sentry + Celery surface them.
                log.warning(
                    "reconcile: verify transient failure for %s: %s",
                    payment.provider_reference, exc,
                )
                continue
            if v.status == "success":
                if v.authorization is not None:
                    payment.method    = v.authorization.channel
                    payment.last4     = v.authorization.last4
                    payment.bank_name = v.authorization.bank
                if is_card_funding_on_anchor(db, tx):
                    # L2: card top up is off for Anchor wallets; never credit
                    # the mirror, flag for ops (card refunded at Paystack).
                    if _claim_payment(db, payment.id, PaymentStatus.success):
                        flag_card_funding_on_anchor(db, tx, tx_svc, source="reconcile")
                        settled += 1
                    continue
                if _claim_payment(db, payment.id, PaymentStatus.success):
                    try:
                        wallet_svc.credit(
                            user_id=tx.user_id,
                            amount=tx.amount,
                            expected_provider=WalletProvider.paystack,
                        )
                    except WalletProviderChanged:
                        # Moved to Anchor between the check and the row lock.
                        flag_card_funding_on_anchor(db, tx, tx_svc, source="reconcile")
                        settled += 1
                        continue
                    except (KycCapExceeded, InsufficientBalance) as exc:
                        # Domain exception on an otherwise-valid payment —
                        # defer. Leave Payment pending so the next tick can
                        # retry (ops may raise the user's cap meanwhile).
                        # Partial state is discarded by the db.rollback().
                        db.rollback()
                        deferred += 1
                        log.warning(
                            "reconcile: DEFERRED credit — ref=%s user=%s err=%s",
                            payment.provider_reference, tx.user_id, exc,
                        )
                        # Skip the transition + settled++; move to next row.
                        continue
                    tx_svc.transition(
                        tx, to_status=TransactionStatus.success,
                        reason="reconcile.verify.success",
                    )
                    settled += 1
            elif v.status == "failed":
                if _claim_payment(db, payment.id, PaymentStatus.failed):
                    tx_svc.transition(
                        tx, to_status=TransactionStatus.failed,
                        reason="reconcile.verify.failed",
                    )
                    # See webhooks.py: only refund outbound tx types.
                    if tx.type in _REFUNDABLE_ON_FAILURE:
                        # Idempotency guard lives in credit_refund: if the
                        # webhook already refunded this tx nothing is
                        # credited again (S3C-P1). An Anchor wallet gets a
                        # staged book transfer, never a bare mirror credit.
                        credit_refund(
                            db,
                            original_tx=tx,
                            amount=tx.amount,
                            reason="reconcile.verify.failed",
                            tx_svc=tx_svc,
                            wallet_svc=wallet_svc,
                        )
                    settled += 1
            # verify=="abandoned" but still within the abandon horizon →
            # leave pending; the over-age sweep above will close it out once
            # it crosses PAYMENT_ABANDON_AFTER_HOURS.
        db.commit()
        return {
            "checked": len(pending), "settled": settled,
            "deferred": deferred, "abandoned": abandoned,
        }
    finally:
        db.close()


def _claim_payment(db, payment_id, target_status: PaymentStatus) -> bool:
    """Atomically flip Payment.status pending → target. Returns True if this call
    won the race. A no-op if the row was already mutated by the webhook handler
    (or a concurrent reconcile run)."""
    locked = (
        db.query(Payment)
        .filter(Payment.id == payment_id)
        .with_for_update()
        .one()
    )
    if locked.status != PaymentStatus.pending:
        return False
    locked.status = target_status
    return True


# ─── Bill reconciliation (Sprint 3 B12) ──────────────────────────────────

# Bill types the reconciler handles. Same membership as REFUNDABLE_ON_FAILURE
# by design; kept as a tuple here for use in `.in_(...)` filters.
_BILL_TX_TYPES = tuple(REFUNDABLE_ON_FAILURE)

# How many consecutive permanent-requery failures (a 4xx on /requery) before
# ops is alerted. Five = ~10 minutes at the 2-min cadence: enough for a blip to
# self-heal, short enough that ops hears quickly. The tx is NOT failed or
# refunded: a 4xx rejects our call (credentials, IP whitelist, malformed id) and
# says nothing about the bill, which may have been delivered. It stays
# `processing`, keeps being requeried, and settles itself once VTPass answers
# again. See S3C-P3 and docs/sop/2026-12-09-refund-and-requery-gaps.md.
_MAX_REQUERY_PERMANENT_ATTEMPTS = 5

# Rows requeried per tick. Picked least-recently-requeried first (never-checked
# first, oldest among those), so a held backlog larger than one batch rotates
# instead of pinning the same oldest rows every tick.
_BATCH_SIZE = 50

# How long VTPass must keep answering 015 (no record of this request_id),
# counted from the first 015, before we believe the request never landed and
# refund. An early 015 proves nothing: the request may still be on its way, and
# refunding then gives the user both the money and the service. VTPass publishes
# no bound, so this is a judgement call.
_NOT_FOUND_REFUND_AFTER = timedelta(minutes=30)

# How old a held tx gets before ops is told. It stays processing and keeps being
# requeried, so it can still settle itself once VTPass answers: nothing proves
# it failed, and a VTPass outage must not fail every purchase in flight.
_HELD_ALERT_AFTER = timedelta(hours=6)


def _flag_held_for_ops(db, tx: Transaction, detail: str) -> bool:
    """Alert ops once about a tx still holding the user's money. The caller
    holds the row lock. Returns True if this call raised the flag."""
    created_at = tx.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    if (
        datetime.now(UTC) - created_at < _HELD_ALERT_AFTER
        or (tx.meta or {}).get("needs_ops_review")
    ):
        return False
    # Flush, not commit: the caller still needs the row lock. The loop commits.
    return flag_tx_for_ops(db, tx, OpsAlertKind.held_unresolved, detail)


def _stamp_requery_attempt(db, tx_id) -> None:
    """Record when this row was last requeried (the fair-rotation key), then
    commit so no row lock is held across the provider call."""
    row = db.execute(
        select(Transaction)
        .where(Transaction.id == tx_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if row is not None and row.status not in _TX_FINAL_STATES:
        row.meta = {**(row.meta or {}), "last_requery_at": datetime.now(UTC).isoformat()}
    db.commit()


@celery_app.task(name="app.workers.tasks.reconcile_tasks.reconcile_pending_bills")
def reconcile_pending_bills() -> dict:
    """Query bill txs in pending/processing >30s, requery VTPass, apply."""
    return asyncio.run(_reconcile_bills())


async def _reconcile_bills() -> dict:
    db = SessionLocal()
    task_redis = None
    try:
        cutoff = datetime.now(UTC) - timedelta(seconds=30)
        pending_bills = (
            db.query(Transaction)
            .filter(
                Transaction.type.in_(_BILL_TX_TYPES),
                Transaction.status.in_([
                    TransactionStatus.pending, TransactionStatus.processing,
                ]),
                Transaction.created_at < cutoff,
            )
            .order_by(
                nulls_first(Transaction.meta["last_requery_at"].as_string().asc()),
                Transaction.created_at.asc(),
            )
            .limit(_BATCH_SIZE)
            .all()
        )
        if not pending_bills:
            return {
                "checked": 0, "settled": 0, "deferred": 0,
                "skipped": 0, "escalated": 0,
            }

        provider = select_vtpass_client()
        tx_svc = TransactionService(db=db)
        wallet_svc = WalletService(db=db)
        # Reconcile worker only calls `apply_provider_result` on bill_svc, but
        # BillService requires a redis client (B4's validate_meter path) and
        # builds its AnchorMoneyService from it lazily. This runs inside its
        # own ``asyncio.run`` loop, so the API's process-wide singleton
        # (``deps.get_redis``, bound to whichever loop first used it) must NOT
        # be used: own client per run, closed in ``finally`` (same as
        # ``anchor_tasks._settle_then_close``). Connects lazily, so no cost
        # when nothing needs it.
        from redis.asyncio import Redis
        task_redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
        bill_svc = BillService(
            db=db, tx_svc=tx_svc, wallet_svc=wallet_svc, provider=provider,
            redis=task_redis,
        )

        settled = 0
        deferred = 0
        skipped = 0
        escalated = 0

        for tx in pending_bills:
            # Release the previous row's lock before this row's await: a
            # row lock must never be held across a provider call, or a
            # webhook blocked on it stalls the event loop. Runs on every
            # path out of the previous iteration (all `continue`s).
            db.commit()
            try:
                _stamp_requery_attempt(db, tx.id)
            except Exception as exc:
                # One row's lock timeout must not kill the batch.
                db.rollback()
                log.warning("reconcile_bills: stamp failed for %s: %s", tx.id, exc)
                continue
            # 1. Ask VTPass what happened to this request_id.
            try:
                result = await provider.requery(request_id=tx.reference)
            except ProviderTemporaryFailure as exc:
                # Network / 5xx / timeout — retry on the next tick.
                log.warning(
                    "reconcile_bills: transient for %s: %s", tx.reference, exc,
                )
                db.expire(tx)
                tx = db.execute(
                    select(Transaction)
                    .where(Transaction.id == tx.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                ).scalar_one()
                if tx.status not in _TX_FINAL_STATES and _flag_held_for_ops(
                    db, tx, str(exc),
                ):
                    escalated += 1
                continue
            except ProviderPermanentFailure as exc:
                # VTPass rejected the requery call itself (4xx). That says
                # nothing about the bill, so never fail or refund on it: the
                # purchase may have been delivered, and a refund would hand
                # out the money AND the service. Count consecutive
                # rejections and alert ops once at the threshold; the row
                # stays processing and keeps being requeried, so it settles
                # itself the moment VTPass answers again (fix credentials or
                # whitelist). See S3C-P3 and the 2026-12-09 SOP.
                #
                # Lock + refresh before touching tx.meta: a webhook may have
                # committed (status, delivered_items) during the requery
                # await, and writing a copy of the stale identity-map meta
                # would erase it. Same expire + populate_existing as below.
                db.expire(tx)
                tx = db.execute(
                    select(Transaction)
                    .where(Transaction.id == tx.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                ).scalar_one()
                if tx.status in _TX_FINAL_STATES:
                    skipped += 1
                    continue
                attempts = int((tx.meta or {}).get("requery_permanent_attempts", 0)) + 1
                tx.meta = {**(tx.meta or {}), "requery_permanent_attempts": attempts}
                db.flush()
                # warning, not error: the one ops_alert ERROR fires at the threshold.
                log.warning(
                    "reconcile_bills: permanent requery error for %s "
                    "(attempt %d/%d): %s",
                    tx.reference, attempts, _MAX_REQUERY_PERMANENT_ATTEMPTS, exc,
                )
                if attempts >= _MAX_REQUERY_PERMANENT_ATTEMPTS and flag_tx_for_ops(
                    db, tx, OpsAlertKind.requery_rejected,
                    f"{exc} (attempts={attempts})",
                ):
                    escalated += 1
                continue
            except Exception as exc:
                # Never let a single bad row kill the batch.
                log.warning(
                    "reconcile_bills: unexpected error for %s: %s",
                    tx.reference, exc,
                )
                continue

            # 2. Lock the tx row. If the vtpass webhook already landed,
            #    the tx will be in a terminal state here — skip.
            #    expire + populate_existing: the webhook may have committed
            #    during the requery await; the identity map would hide it.
            db.expire(tx)
            locked = db.execute(
                select(Transaction)
                .where(Transaction.id == tx.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one()
            if locked.status in _TX_FINAL_STATES:
                skipped += 1
                continue
            if "requery_permanent_attempts" in (locked.meta or {}):
                # A real answer ends the rejection streak (only consecutive
                # rejections count towards the ops alert).
                locked.meta = {
                    k: v for k, v in locked.meta.items() if k != "requery_permanent_attempts"
                }
                db.flush()

            # 2b. 015 becomes a refund once it has lasted past the grace
            #     window, but only for a purchase that reached the provider
            #     step (processing: a pending tx may never have been debited)
            #     and that VTPass never acknowledged. Nothing else pending is
            #     refunded; past the alert window ops hears about it once.
            if (
                result.status == BillDeliveryStatus.pending
                and result.code == REQUERY_NOT_FOUND_CODE
                and locked.status == TransactionStatus.processing
                and not (locked.meta or {}).get("vtpass_acknowledged")
            ):
                now = datetime.now(UTC)
                first_seen = (locked.meta or {}).get("requery_not_found_since")
                if first_seen is None:
                    locked.meta = {
                        **(locked.meta or {}),
                        "requery_not_found_since": now.isoformat(),
                    }
                    db.flush()
                elif now - datetime.fromisoformat(first_seen) >= _NOT_FOUND_REFUND_AFTER:
                    result = result.model_copy(
                        update={"status": BillDeliveryStatus.failed}
                    )
            if result.status == BillDeliveryStatus.pending and _flag_held_for_ops(
                db, locked, f"code {result.code}",
            ):
                escalated += 1

            # 3. Apply via the shared BillService path. Domain exceptions
            #    (S2C-8 taxonomy): defer rather than leave partial state.
            try:
                bill_svc.apply_provider_result(
                    tx=locked, amount=locked.amount, result=result,
                )
                settled += 1
            except (KycCapExceeded, InsufficientBalance) as exc:
                db.rollback()
                deferred += 1
                log.warning(
                    "reconcile_bills: DEFERRED — ref=%s user=%s err=%s",
                    locked.reference, locked.user_id, exc,
                )
                continue

        db.commit()
        return {
            "checked":   len(pending_bills),
            "settled":   settled,
            "deferred":  deferred,
            "skipped":   skipped,
            "escalated": escalated,
        }
    finally:
        db.close()
        if task_redis is not None:
            await task_redis.aclose()


# ─── DVA inbound-funding reconciliation (backend must-fix #2) ─────────────
#
# The DVA funding webhook (webhooks.py, dedicated_nuban charge.success) is NOT
# atomic: it commits the WebhookEvent dedup row + a pending wallet_funding tx
# BEFORE crediting the wallet. A crash between those steps leaves the tx stuck
# `pending` with the money uncredited; Paystack's redelivery then dedups on
# provider_event_id and drops the credit forever. This sweep recovers those.
#
# NO DOUBLE-CREDIT is the invariant. Two crash sub-cases both leave the tx
# `pending`, and the sweep can't tell them apart by status alone:
#   (A) crash before the credit         -> wallet NOT credited -> MUST credit.
#   (B) crash after the credit, before  -> wallet ALREADY credited, tx still
#       tx->success                        pending -> MUST NOT credit again.
# We therefore make the credit itself idempotent: WalletService.credit is
# called with idempotency_key=tx.reference, which records a uniquely-
# constrained wallet_credit_keys marker in the SAME commit as the balance
# change. The live webhook path passes the same key, so in sub-case (B) the
# marker already exists, the sweep's credit collides and no-ops, and we only
# transition the tx to success.

# Grace window: a tx younger than this may still be in-flight on the live
# webhook path, so we leave it alone — the sweep must never race live credits.
# The live credit+transition completes in milliseconds; 5 minutes is
# comfortably beyond any realistic latency while still recovering promptly.
_DVA_RECONCILE_GRACE_SECONDS = 300


def _dva_channel_filter(db: Session) -> "ColumnElement[bool]":
    """SQL-level predicate for `meta.funding_channel == "dedicated_nuban"`.

    `Transaction.meta` is `JSON().with_variant(JSONB(), "postgresql")` — plain
    TEXT-backed JSON on SQLite, native JSONB on Postgres. There's no single
    SQLAlchemy expression that compiles correctly on both (the generic JSON
    comparator doesn't expose `.astext`, and `.op("->>")` isn't valid SQLite
    syntax on older SQLite builds), so branch on the bound dialect, same
    pattern as the ON-CONFLICT/IntegrityError dialect split in
    PushTokensService — one portable behavior, two dialect-specific
    implementations.
    """
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        return cast(Transaction.meta, JSONB)["funding_channel"].astext == "dedicated_nuban"
    # SQLite (test suite) and any other dialect: meta is stored as TEXT,
    # extract via the json1 extension's json_extract().
    return func.json_extract(Transaction.meta, "$.funding_channel") == "dedicated_nuban"


@celery_app.task(name="app.workers.tasks.reconcile_tasks.reconcile_dva_funding")
def reconcile_dva_funding() -> dict:
    """Recover DVA inbound-funding credits dropped by a mid-webhook crash.

    Finds wallet_funding txns stuck `pending` with
    meta.funding_channel == "dedicated_nuban" older than the grace window,
    then credits (idempotently) + transitions each to success. Synchronous —
    no external calls, pure DB — so no asyncio wrapper (unlike the Paystack /
    VTPass reconcilers which await a provider client)."""
    db = SessionLocal()
    try:
        cutoff = datetime.now(UTC) - timedelta(seconds=_DVA_RECONCILE_GRACE_SECONDS)
        # funding_channel match MUST happen in SQL, before .limit(50) — not in
        # Python after it. Orphaned card-funding pending wallet_funding txns
        # (meta has no funding_channel) can accumulate; if the query pulled
        # 50 rows and only then filtered to dedicated_nuban, a backlog of 50+
        # orphans would fill the whole window and shadow a genuinely stuck
        # DVA credit below it — starving recovery indefinitely. See the
        # Important review fix covered by
        # test_orphaned_non_dva_backlog_does_not_starve_genuine_recovery.
        stuck = (
            db.query(Transaction)
            .filter(
                Transaction.type == TransactionType.wallet_funding,
                Transaction.status == TransactionStatus.pending,
                Transaction.created_at < cutoff,
                _dva_channel_filter(db),
            )
            .limit(50)
            .all()
        )
        if not stuck:
            return {"checked": 0, "recovered": 0, "skipped": 0}

        wallet_svc = WalletService(db=db)
        tx_svc = TransactionService(db=db)
        recovered = 0
        skipped = 0

        for tx in stuck:
            # Lock order: wallet row first, then the tx row, the same as the
            # live webhook (forward_dva_credit locks the wallet; the credit
            # holds it). The reverse order can deadlock against it.
            wallet_svc.lock_wallets([tx.user_id])
            # Re-lock the tx. If the live webhook (or a prior sweep tick) beat
            # us to it, it's no longer pending — skip rather than double-handle.
            locked = (
                db.query(Transaction)
                .filter(Transaction.id == tx.id)
                .with_for_update()
                .one()
            )
            if locked.status != TransactionStatus.pending:
                db.rollback()  # release the wallet lock taken above
                skipped += 1
                continue

            # Phase 7 L11: a wallet now on Anchor is forwarded through Master
            # (the sweep re-drives a credit the webhook never staged).
            try:
                forwarded = AnchorMoneyService(db, None, None).forward_dva_credit(locked)
            except Exception as exc:
                db.rollback()
                log.warning(
                    "reconcile_dva: forward failed ref=%s user=%s err=%s",
                    locked.reference, locked.user_id, type(exc).__name__,
                )
                continue
            if forwarded:
                recovered += 1
                continue

            # Idempotent credit keyed on the tx reference. Sub-case (A) credits
            # once; sub-case (B) collides on the marker and no-ops. LOCK policy:
            # landed money is never rejected — over-cap credits in full and
            # spend-locks, exactly like the live DVA path.
            try:
                wallet_svc.credit(
                    user_id=locked.user_id,
                    amount=locked.amount,
                    over_cap=OverCapPolicy.LOCK,
                    idempotency_key=locked.reference,
                )
            except Exception as exc:
                # Never let one bad row kill the batch. Discard partial state
                # and move on; the next tick retries.
                db.rollback()
                log.warning(
                    "reconcile_dva: credit failed ref=%s user=%s err=%s",
                    locked.reference, locked.user_id, exc,
                )
                continue

            tx_svc.transition(
                locked,
                to_status=TransactionStatus.success,
                reason="reconcile.dva.recovered",
            )
            recovered += 1

        db.commit()
        return {"checked": len(stuck), "recovered": recovered, "skipped": skipped}
    finally:
        db.close()


# ─── DVA assignment reconciliation (recover stuck provisioning) ───────────
#
# Provisioning a DVA is async: POST /wallet/virtual-account creates the
# customer and requests an account; Paystack later assigns it and notifies via
# the customeridentification.* / dedicatedaccount.assign.* webhooks. If those
# are missed or (as in the prod incident) rejected, the account number never
# lands and the VA hangs in pending_identity/pending_assign forever — the UI
# polls GET /wallet/virtual-account indefinitely with no self-healing.
#
# This sweep is that self-healing: for every VA stuck pending past the grace
# window it asks Paystack directly (by customer_code) whether an account was
# assigned, and backfills it. Idempotent against the live webhook via a row
# lock — if the webhook already activated the VA, we skip.

# A freshly-provisioned VA is legitimately pending for a short while as Paystack
# assigns the account; only sweep ones older than this so we don't fight the
# live webhook path.
_DVA_ASSIGN_RECONCILE_GRACE_SECONDS = 180

# Give-up window: a VA still pending this long with NO account assignable from
# Paystack is treated as unrecoverable and marked `failed`, so the user can
# re-provision (provision() is idempotent on pending_* and would otherwise wedge
# the row forever). Set well beyond real assignment latency (seconds–minutes) so
# a legitimately slow assignment is never failed prematurely; a late assign
# webhook can still re-activate a failed row.
_DVA_ASSIGN_GIVEUP_SECONDS = 1800  # 30 minutes


@celery_app.task(
    name="app.workers.tasks.reconcile_tasks.reconcile_pending_dva_assign"
)
def reconcile_pending_dva_assign() -> dict:
    return asyncio.run(_reconcile_dva_assign())


async def _reconcile_dva_assign() -> dict:
    """Backfill DVAs whose assignment webhook was missed/rejected.

    Finds VirtualAccounts stuck pending_identity/pending_assign past the grace
    window, asks Paystack for the customer's assigned account, and activates the
    row when one exists. Awaits the provider, so — like the payment/bill
    reconcilers — it runs under asyncio.run via the celery wrapper above."""
    db = SessionLocal()
    try:
        client = select_paystack_client()
        cutoff = datetime.now(UTC) - timedelta(
            seconds=_DVA_ASSIGN_RECONCILE_GRACE_SECONDS
        )
        stuck = (
            db.query(VirtualAccount)
            .filter(
                VirtualAccount.status.in_(
                    [
                        VirtualAccountStatus.pending_identity,
                        VirtualAccountStatus.pending_assign,
                    ]
                ),
                VirtualAccount.created_at < cutoff,
            )
            .limit(50)
            .all()
        )
        if not stuck:
            return {"checked": 0, "recovered": 0, "skipped": 0, "failed": 0}

        giveup_cutoff = datetime.now(UTC) - timedelta(
            seconds=_DVA_ASSIGN_GIVEUP_SECONDS
        )
        recovered = 0
        skipped = 0
        failed = 0
        for va in stuck:
            try:
                details = await client.fetch_customer_dedicated_account(
                    customer_code=va.paystack_customer_code
                )
            except Exception as exc:
                # Provider hiccup on one row must not kill the batch; the next
                # tick retries.
                log.warning(
                    "reconcile_dva_assign: fetch failed customer=%s err=%s",
                    va.paystack_customer_code, exc,
                )
                skipped += 1
                continue

            if details is None or not details.account_number:
                # No account assignable from Paystack. Either assignment is
                # still in flight (leave pending), or it's been stuck so long
                # it's unrecoverable — e.g. the account was deleted on the
                # Paystack dashboard — in which case fail it so the user can
                # re-provision (a pending_* row wedges provision() forever).
                created = va.created_at
                if created.tzinfo is None:
                    created = created.replace(tzinfo=UTC)
                if created >= giveup_cutoff:
                    skipped += 1
                    continue
                locked = (
                    db.query(VirtualAccount)
                    .filter(VirtualAccount.id == va.id)
                    .with_for_update()
                    .one()
                )
                if locked.status not in (
                    VirtualAccountStatus.pending_identity,
                    VirtualAccountStatus.pending_assign,
                ):
                    skipped += 1
                    continue
                locked.status = VirtualAccountStatus.failed
                locked.failure_reason = (
                    "Account setup did not complete. Please try again."
                )
                db.commit()
                failed += 1
                user = db.query(User).filter(User.id == locked.user_id).first()
                if user is not None:
                    dispatch_delay(
                        user_id=str(locked.user_id),
                        user_email=user.email,
                        event=NotificationEvent.dva_failed,
                        context=build_dva_context(
                            status="failed", reason=locked.failure_reason
                        ),
                    )
                continue

            # Re-lock: the live assign webhook may have activated this row
            # between the query and now. If so, skip rather than double-write.
            locked = (
                db.query(VirtualAccount)
                .filter(VirtualAccount.id == va.id)
                .with_for_update()
                .one()
            )
            if locked.status == VirtualAccountStatus.active:
                skipped += 1
                continue

            locked.account_number = details.account_number
            locked.account_name = details.account_name
            locked.bank_name = details.bank_name
            locked.bank_slug = details.bank_slug
            locked.dedicated_account_id = details.dedicated_account_id
            locked.status = VirtualAccountStatus.active
            locked.failure_reason = None
            try:
                db.commit()
            except Exception as exc:
                # e.g. account_number unique collision — discard and move on.
                db.rollback()
                log.warning(
                    "reconcile_dva_assign: backfill commit failed customer=%s err=%s",
                    va.paystack_customer_code, exc,
                )
                skipped += 1
                continue

            recovered += 1
            user = db.query(User).filter(User.id == locked.user_id).first()
            if user is not None:
                dispatch_delay(
                    user_id=str(locked.user_id),
                    user_email=user.email,
                    event=NotificationEvent.dva_ready,
                    context=build_dva_context(
                        status="active",
                        account_number=locked.account_number,
                        bank_name=locked.bank_name,
                    ),
                )
        return {
            "checked": len(stuck),
            "recovered": recovered,
            "skipped": skipped,
            "failed": failed,
        }
    finally:
        db.close()
