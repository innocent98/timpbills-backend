"""Gift card code retrieval (Sogo). Sweeps are added by the reconcile task."""

from __future__ import annotations

import asyncio

from redis import Redis as SyncRedis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import TransactionType
from app.db.models.transaction import Transaction
from app.db.session import SessionLocal
from app.integrations.sogo.errors import SogoNotFound, SogoPermanentError, SogoTemporaryError
from app.services.gift_card_service import GiftCardFinaliser, normalise_sogo_status
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService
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
    finaliser = GiftCardFinaliser(
        db=db,
        tx_service=TransactionService(db=db),
        wallet=WalletService(db=db),
        bill_service=None,  # store_codes never refunds
    )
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
