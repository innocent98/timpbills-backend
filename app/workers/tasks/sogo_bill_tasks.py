"""Sogo bills tasks: betting reconcile sweep, ePIN reconcile sweep, ePIN pack fetch."""

from __future__ import annotations

import asyncio
from decimal import Decimal

from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.session import SessionLocal
from app.integrations.sogo.errors import SogoNotFound, SogoPermanentError, SogoTemporaryError
from app.services.epin_service import EpinPackStore
from app.services.gift_card_service import normalise_sogo_status
from app.services.ops_alerts import OpsAlertKind
from app.services.sogo_bill_finaliser import SogoBillFinaliser, notify_epin_ready
from app.workers.celery_app import celery_app
from app.workers.tasks.gift_card_tasks import (
    _CODES_OPS_AFTER,
    POLL_THROTTLE_SECONDS,
    SogoSweepSpec,
    _age,
    _lock,
    _sync_redis,
    reconcile_sogo_orders_impl,
)


async def _bills_lookup(sogo, ref, key):
    """By Sogo's reference when we have it, else by OUR idempotency key (the
    lost-response lookup: a 404 there means Sogo never created the order)."""
    if ref:
        return await sogo.get_bill_transaction(ref, by_key=False)
    return await sogo.get_bill_transaction(key, by_key=True)


def _betting_replay_args(tx: Transaction, meta: dict, key: str) -> dict:
    return {
        "provider": str(meta["bet_provider"]),
        "account_id": str(meta["account_id"]),
        "amount": Decimal(tx.amount) - Decimal(tx.fee),
        "idempotency_key": key,
    }


async def _betting_send(sogo, **kwargs):
    return await sogo.bet_fund(**kwargs)


BETTING_SWEEP = SogoSweepSpec(
    label="betting",
    types=(TransactionType.betting_funding,),
    finaliser=SogoBillFinaliser,
    alert_kind=OpsAlertKind.sogo_bill_unresolved,
    lookup=_bills_lookup,
    build_replay=_betting_replay_args,
    send_replay=_betting_send,
    flag_stuck_processing=True,
)


async def reconcile_betting_impl(db: Session, sogo) -> dict:
    return await reconcile_sogo_orders_impl(db, sogo, BETTING_SWEEP)


@celery_app.task(name="app.workers.tasks.sogo_bill_tasks.reconcile_betting")
def reconcile_betting() -> dict:
    from app.integrations.sogo.factory import select_sogo_client

    db = SessionLocal()
    try:
        return asyncio.run(reconcile_betting_impl(db, select_sogo_client()))
    finally:
        db.close()


# ── ePIN ────────────────────────────────────────────────────────────────


def _epin_replay_args(tx: Transaction, meta: dict, key: str) -> dict:
    from app.services.epin_service import NETWORKS

    return {
        "network": NETWORKS[str(meta["network"])][0],
        "denomination": int(meta["denomination"]),
        "quantity": int(meta["quantity"]),
        "idempotency_key": key,
    }


async def _epin_send(sogo, **kwargs):
    return await sogo.epin_buy(**kwargs)


EPIN_SWEEP = SogoSweepSpec(
    label="epin",
    types=(TransactionType.epin,),
    finaliser=SogoBillFinaliser,
    alert_kind=OpsAlertKind.sogo_bill_unresolved,
    lookup=_bills_lookup,
    build_replay=_epin_replay_args,
    send_replay=_epin_send,
    flag_stuck_processing=True,
)


async def reconcile_epin_impl(db: Session, sogo) -> dict:
    return await reconcile_sogo_orders_impl(db, sogo, EPIN_SWEEP)


@celery_app.task(name="app.workers.tasks.sogo_bill_tasks.reconcile_epin")
def reconcile_epin() -> dict:
    from app.integrations.sogo.factory import select_sogo_client

    db = SessionLocal()
    try:
        return asyncio.run(reconcile_epin_impl(db, select_sogo_client()))
    finally:
        db.close()


async def fetch_epin_packs_impl(db: Session, reference: str, sogo, redis) -> str:
    """Fetch and seal the packs of one completed order. Outcome: skipped |
    throttled | pending | delivered. Logs references only, never bodies or bytes."""
    tx = db.execute(
        select(Transaction).where(Transaction.reference == reference)
    ).scalar_one_or_none()
    meta = (tx.meta or {}) if tx is not None else {}
    if (
        tx is None
        or tx.type is not TransactionType.epin
        or tx.status is not TransactionStatus.success
        or meta.get("packs_status") != "pending"
    ):
        return "skipped"
    sogo_reference = meta.get("sogo_reference")
    if not sogo_reference:
        log.warning("epin fetch: no sogo_reference tx=%s", reference)
        return "skipped"
    try:
        if not redis.set(f"sogo:poll:{reference}", "1", nx=True, ex=POLL_THROTTLE_SECONDS):
            return "throttled"
    except RedisError as exc:
        log.warning("epin fetch: throttle unavailable err=%s", type(exc).__name__)

    db.rollback()  # no read transaction held open across the provider calls
    try:
        stx = await sogo.get_bill_transaction(str(sogo_reference), by_key=False)
    except SogoNotFound:
        log.warning("epin fetch: sogo has no transaction yet tx=%s", reference)
        return "pending"
    except (SogoTemporaryError, SogoPermanentError) as exc:
        log.warning("epin fetch: sogo error tx=%s code=%s", reference, exc.code)
        return "pending"
    if normalise_sogo_status(stx.status) != "completed" or not stx.epin_cards:
        return "pending"

    images: list[tuple[int, dict, str, bytes]] = []
    for idx, card in enumerate(stx.epin_cards):
        try:
            img = await sogo.epin_image(card)
        except (SogoTemporaryError, SogoPermanentError, SogoNotFound) as exc:
            log.warning(
                "epin fetch: image unavailable tx=%s idx=%s code=%s", reference, idx, exc.code
            )
            continue
        if img is not None:
            images.append((idx, card, img[0], img[1]))

    tx = db.execute(
        select(Transaction)
        .where(Transaction.reference == reference)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    if (tx.meta or {}).get("packs_status") != "pending":
        db.rollback()
        return "skipped"
    store = EpinPackStore(db)
    for idx, card, ctype, data in images:
        store.store_pack(tx, card, idx, ctype, data)
    have = store.count(tx)
    want = int((tx.meta or {}).get("quantity") or 1)
    if have < want:
        db.commit()  # keep the packs we have; the sweep fills the rest
        return "pending"
    tx.meta = {**(tx.meta or {}), "packs_status": "delivered", "pack_count": have}
    db.commit()
    notify_epin_ready(tx)
    return "delivered"


@celery_app.task(name="app.workers.tasks.sogo_bill_tasks.fetch_epin_packs")
def fetch_epin_packs(reference: str) -> str:
    from app.integrations.sogo.factory import select_sogo_client

    db = SessionLocal()
    redis = _sync_redis()
    try:
        return asyncio.run(fetch_epin_packs_impl(db, reference, select_sogo_client(), redis))
    finally:
        db.close()
        redis.close()


async def fetch_pending_epin_packs_impl(db: Session, sogo, redis) -> dict:
    refs = (
        db.execute(
            select(Transaction.reference)
            .where(
                Transaction.type == TransactionType.epin,
                Transaction.status == TransactionStatus.success,
                Transaction.meta["packs_status"].as_string() == "pending",
            )
            .order_by(Transaction.created_at.asc())
            .limit(50)
        )
        .scalars()
        .all()
    )
    out = {"checked": len(refs), "delivered": 0, "ops_review": 0, "errors": 0}
    for reference in refs:
        try:
            db.commit()
            tx = _lock(
                db,
                db.execute(
                    select(Transaction.id).where(Transaction.reference == reference)
                ).scalar_one(),
            )
            if (tx.meta or {}).get("packs_status") != "pending":
                db.rollback()
                continue
            if _age(tx) >= _CODES_OPS_AFTER:
                tx.meta = {
                    **(tx.meta or {}),
                    "packs_status": "ops_review",
                    "needs_ops_review": True,
                }
                db.commit()
                log.error("epin packs still pending after 24h ref=%s", reference)
                out["ops_review"] += 1
                continue
            db.rollback()
            if await fetch_epin_packs_impl(db, reference, sogo, redis) == "delivered":
                out["delivered"] += 1
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the sweep
            db.rollback()
            out["errors"] += 1
            log.warning(
                "fetch_pending_epin_packs: row failed ref=%s err=%s", reference, type(exc).__name__
            )
    return out


@celery_app.task(name="app.workers.tasks.sogo_bill_tasks.fetch_pending_epin_packs")
def fetch_pending_epin_packs() -> dict:
    from app.integrations.sogo.factory import select_sogo_client

    db = SessionLocal()
    redis = _sync_redis()
    try:
        return asyncio.run(fetch_pending_epin_packs_impl(db, select_sogo_client(), redis))
    finally:
        db.close()
        redis.close()
