"""Gift card tasks (Sogo): code retrieval, reconcile sweep, pending-code sweep."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from redis import Redis as SyncRedis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.session import SessionLocal
from app.integrations.sogo.errors import SogoNotFound, SogoPermanentError, SogoTemporaryError
from app.services.gift_card_service import (
    _FINAL_TX_STATES,
    GiftCardCodeStore,
    GiftCardFinaliser,
    normalise_sogo_status,
)
from app.services.transaction_service import TransactionService
from app.services.wallet_service import InsufficientBalance, KycCapExceeded, WalletService
from app.workers.celery_app import celery_app

POLL_THROTTLE_SECONDS = 10


def _sync_redis() -> SyncRedis:
    return SyncRedis.from_url(settings.REDIS_URL, decode_responses=True)


async def fetch_gift_card_codes_impl(db: Session, reference: str, sogo, redis) -> str:
    """Fetch and store the codes for one tx. Returns an outcome string:
    skipped | throttled | pending | delivered. Logs references only, never
    response bodies."""
    tx = db.execute(
        select(Transaction).where(Transaction.reference == reference)
    ).scalar_one_or_none()
    meta = (tx.meta or {}) if tx is not None else {}
    if (
        tx is None
        or tx.type is not TransactionType.gift_card
        or meta.get("codes_status") != "pending"
    ):
        return "skipped"
    sogo_reference = meta.get("sogo_reference")
    if not sogo_reference:
        log.warning("gift card fetch: no sogo_reference tx=%s", reference)
        return "skipped"

    try:
        if not redis.set(f"sogo:poll:{reference}", "1", nx=True, ex=POLL_THROTTLE_SECONDS):
            return "throttled"
    except RedisError as exc:
        log.warning("gift card fetch: throttle unavailable err=%s", type(exc).__name__)

    db.rollback()  # no read transaction held open across the provider call
    try:
        stx = await sogo.get_transaction(sogo_reference)
    except SogoNotFound:
        log.warning("gift card fetch: sogo has no transaction yet tx=%s", reference)
        return "pending"
    except (SogoTemporaryError, SogoPermanentError) as exc:
        log.warning(
            "gift card fetch: sogo error tx=%s err=%s code=%s",
            reference,
            type(exc).__name__,
            exc.code,
        )
        return "pending"

    if normalise_sogo_status(stx.status) != "completed":
        return "pending"
    tx = db.execute(
        select(Transaction)
        .where(Transaction.reference == reference)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    if (tx.meta or {}).get("codes_status") != "pending":
        db.rollback()
        return "skipped"
    finaliser = GiftCardCodeStore(db)
    stored = finaliser.store_codes(tx, stx.gift_card_codes)
    if not stored:
        db.rollback()
    return "delivered" if stored else "pending"


@celery_app.task(name="app.workers.tasks.gift_card_tasks.fetch_gift_card_codes")
def fetch_gift_card_codes(reference: str) -> str:
    from app.integrations.sogo.factory import select_sogo_client

    db = SessionLocal()
    redis = _sync_redis()
    try:
        return asyncio.run(fetch_gift_card_codes_impl(db, reference, select_sogo_client(), redis))
    finally:
        db.close()
        redis.close()


# ── reconcile sweep (spec 5.7: a 404 alone never refunds) ───────────────

_REPLAY_AFTER = timedelta(minutes=30)
_HELD_ALERT_AFTER = timedelta(hours=6)
_MAX_REPLAYS = 5
_CODES_OPS_AFTER = timedelta(hours=24)
# Sogo answers that prove no order exists or can exist for this request.
_DEFINITIVE_REPLAY_CODES = frozenset(
    {
        "insufficient_funds",
        "validation_failed",
        "out_of_stock",
        "price_changed",
        "invalid_product",
        "product_not_found",
        "amount_exceeds_expected",
    }
)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _age(tx: Transaction) -> timedelta:
    return datetime.now(UTC) - _aware(tx.created_at)


def _is_acknowledged(meta: dict) -> bool:
    """Sogo has seen this order: a stored reference, an acknowledgement flag or
    any webhook-applied status. Sandbox GET always 404s, so these win."""
    return bool(
        meta.get("sogo_reference") or meta.get("sogo_acknowledged") or meta.get("sogo_status")
    )


def _flag_ops(db: Session, tx: Transaction, detail: str) -> bool:
    """Tell ops once; the caller holds the row lock (flush, the loop commits)."""
    if (tx.meta or {}).get("needs_ops_review"):
        return False
    tx.meta = {**(tx.meta or {}), "needs_ops_review": True}
    db.flush()
    log.error(
        "reconcile_gift_cards: tx needs ops review ref=%s status=%s detail=%s",
        tx.reference,
        tx.status.value,
        detail,
    )
    return True


def _lock(db: Session, tx_id) -> Transaction:
    return db.execute(
        select(Transaction)
        .where(Transaction.id == tx_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()


async def reconcile_gift_cards_impl(db: Session, sogo) -> dict:
    cutoff = datetime.now(UTC) - timedelta(seconds=30)
    pending = (
        db.execute(
            select(Transaction)
            .where(
                Transaction.type == TransactionType.gift_card,
                Transaction.status.in_([TransactionStatus.pending, TransactionStatus.processing]),
                Transaction.created_at < cutoff,
            )
            .limit(50)
        )
        .scalars()
        .all()
    )
    out = {"checked": len(pending), "settled": 0, "deferred": 0, "skipped": 0, "escalated": 0}
    if not pending:
        return out
    tx_svc = TransactionService(db=db)
    # The finaliser's refund path only needs the tx and wallet services.
    fin = GiftCardFinaliser(db, tx_svc, WalletService(db=db), None)

    def apply(tx: Transaction, status: str, ref: str | None, reason: str | None = None) -> None:
        try:
            fin.apply_sogo_status(tx, status, sogo_reference=ref, source="reconcile", reason=reason)
            out["settled"] += 1
        except (KycCapExceeded, InsufficientBalance) as exc:
            db.rollback()
            out["deferred"] += 1
            log.warning("reconcile_gift_cards: DEFERRED ref=%s err=%s", tx.reference, exc)

    for row in pending:
        # Never hold a row lock across a Sogo call.
        db.commit()
        tx_id = row.id
        meta = row.meta or {}
        key, ref = meta.get("sogo_idempotency_key"), meta.get("sogo_reference")
        if not (ref or key):
            continue  # never reached Sogo; nothing to ask
        not_found = False
        try:
            stx = await sogo.get_transaction(ref or key)
        except SogoNotFound:
            not_found = True
            stx = None
        except (SogoTemporaryError, SogoPermanentError) as exc:
            log.warning("reconcile_gift_cards: lookup error ref=%s err=%s", row.reference, exc)
            tx = _lock(db, tx_id)
            if tx.status not in _FINAL_TX_STATES and _age(tx) >= _HELD_ALERT_AFTER:
                out["escalated"] += int(_flag_ops(db, tx, "lookup_error"))
            continue

        tx = _lock(db, tx_id)
        if tx.status in _FINAL_TX_STATES:
            out["skipped"] += 1
            continue
        if not not_found:
            apply(tx, stx.status, stx.reference)
            continue

        # 404: never refund on it alone.
        meta = tx.meta or {}
        attempts = int(meta.get("sogo_replay_attempts", 0))
        if (
            _is_acknowledged(meta)
            or tx.status is not TransactionStatus.processing
            or _age(tx) < _REPLAY_AFTER
        ):
            if _age(tx) >= _HELD_ALERT_AFTER:
                out["escalated"] += int(_flag_ops(db, tx, "sogo_404_held"))
            continue
        if attempts >= _MAX_REPLAYS or _age(tx) >= _HELD_ALERT_AFTER:
            out["escalated"] += int(_flag_ops(db, tx, "replay_exhausted"))
            continue

        # Replay with the SAME key and the body rebuilt from meta. Count the
        # attempt before the call so a crash mid-call still counts.
        try:
            body = {
                "product_id": int(meta["product_id"]),
                "amount": Decimal(str(meta["face_amount"])),
                "quantity": int(meta.get("quantity", 1)),
                "expected_amount_ngn": Decimal(tx.amount) - Decimal(tx.fee),
                "idempotency_key": meta["sogo_idempotency_key"],
            }
        except (KeyError, ValueError, ArithmeticError):
            out["escalated"] += int(_flag_ops(db, tx, "replay_body_unbuildable"))
            continue
        attempts += 1
        tx.meta = {
            **meta,
            "sogo_replay_attempts": attempts,
            "sogo_last_replay_at": datetime.now(UTC).isoformat(),
        }
        db.commit()
        reject_code: str | None = None
        returned = None
        try:
            returned = await sogo.buy(**body)
        except SogoPermanentError as exc:
            if exc.code in _DEFINITIVE_REPLAY_CODES or exc.http_status in (400, 422):
                reject_code = exc.code or str(exc.http_status)
            else:
                log.warning("reconcile_gift_cards: replay refused ref=%s err=%s", tx.reference, exc)
        except SogoTemporaryError as exc:
            log.warning("reconcile_gift_cards: replay temporary ref=%s err=%s", tx.reference, exc)

        tx = _lock(db, tx_id)
        if tx.status in _FINAL_TX_STATES:
            out["skipped"] += 1
            continue
        if returned is not None:
            tx.meta = {
                **(tx.meta or {}),
                "sogo_reference": (tx.meta or {}).get("sogo_reference") or returned.reference,
                "sogo_acknowledged": True,
            }
            db.flush()
            apply(tx, returned.status, returned.reference)
        elif reject_code is not None:
            apply(tx, "failed", None, reason=f"sogo_replay_rejected:{reject_code}")
        elif attempts >= _MAX_REPLAYS:
            out["escalated"] += int(_flag_ops(db, tx, "replay_exhausted"))
    db.commit()
    return out


@celery_app.task(name="app.workers.tasks.gift_card_tasks.reconcile_gift_cards")
def reconcile_gift_cards() -> dict:
    from app.integrations.sogo.factory import select_sogo_client

    db = SessionLocal()
    try:
        return asyncio.run(reconcile_gift_cards_impl(db, select_sogo_client()))
    finally:
        db.close()


# ── pending-code sweep ──────────────────────────────────────────────────


async def fetch_pending_gift_card_codes_impl(db: Session, sogo, redis) -> dict:
    refs = (
        db.execute(
            select(Transaction.reference)
            .where(
                Transaction.type == TransactionType.gift_card,
                Transaction.status == TransactionStatus.success,
                Transaction.meta["codes_status"].as_string() == "pending",
            )
            .limit(50)
        )
        .scalars()
        .all()
    )
    out = {"checked": len(refs), "delivered": 0, "ops_review": 0}
    for reference in refs:
        db.commit()
        tx = _lock(db, db.execute(
            select(Transaction.id).where(Transaction.reference == reference)
        ).scalar_one())
        if (tx.meta or {}).get("codes_status") != "pending":
            db.rollback()
            continue
        if _age(tx) >= _CODES_OPS_AFTER:
            tx.meta = {**(tx.meta or {}), "codes_status": "ops_review", "needs_ops_review": True}
            db.commit()
            log.error("gift card codes still pending after 24h ref=%s", reference)
            out["ops_review"] += 1
            continue
        db.rollback()
        if await fetch_gift_card_codes_impl(db, reference, sogo, redis) == "delivered":
            out["delivered"] += 1
    return out


@celery_app.task(name="app.workers.tasks.gift_card_tasks.fetch_pending_gift_card_codes")
def fetch_pending_gift_card_codes() -> dict:
    from app.integrations.sogo.factory import select_sogo_client

    db = SessionLocal()
    redis = _sync_redis()
    try:
        return asyncio.run(fetch_pending_gift_card_codes_impl(db, select_sogo_client(), redis))
    finally:
        db.close()
        redis.close()
