"""Virtual card background work (plan Task C3 onward).

``sweep_card_creates`` (every 2 minutes) moves ``creating`` cards on: waits
for an unknown fee debit, creates or finds the card at Anchor, activates it,
or after 30 minutes fails it and refunds the fee once.
``sweep_card_transfers`` (every minute) looks up card fundings and moves
back whose answer Anchor has not given yet (C4).
``reconcile_cards`` (daily) compares each card's balance at Anchor with our
transfers and payments and alerts ops on a difference (C5). Ids and counts only.
"""

from __future__ import annotations

import asyncio

from app.core.config import settings
from app.core.logger import log
from app.db.session import SessionLocal
from app.workers.celery_app import celery_app


async def _sweep_creates() -> dict[str, int]:
    from redis.asyncio import Redis  # noqa: PLC0415

    from app.integrations.anchor.client import shutdown_http  # noqa: PLC0415
    from app.services.card_service import card_service_for, sweep_creating_cards  # noqa: PLC0415

    db = SessionLocal()
    redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        return await sweep_creating_cards(card_service_for(db, redis))
    finally:
        db.close()
        await redis.aclose()
        await shutdown_http()


@celery_app.task(name="app.workers.tasks.card_tasks.sweep_card_creates")
def sweep_card_creates() -> dict[str, int]:
    counts = asyncio.run(_sweep_creates())
    if counts:
        log.info("card_create_sweep %s", counts)
    return counts


async def _sweep_transfers() -> dict[str, int]:
    from redis.asyncio import Redis  # noqa: PLC0415

    from app.integrations.anchor.client import shutdown_http  # noqa: PLC0415
    from app.services.card_funding_service import (  # noqa: PLC0415
        card_funding_service_for,
        sweep_card_transfers,
    )

    db = SessionLocal()
    redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        return await sweep_card_transfers(card_funding_service_for(db, redis))
    finally:
        db.close()
        await redis.aclose()
        await shutdown_http()


@celery_app.task(name="app.workers.tasks.card_tasks.sweep_card_transfer_rows")
def sweep_card_transfer_rows() -> dict[str, int]:
    counts = asyncio.run(_sweep_transfers())
    if counts:
        log.info("card_transfer_sweep %s", counts)
    return counts


async def _reconcile_cards() -> dict[str, int]:
    from app.integrations.anchor.client import shutdown_http  # noqa: PLC0415
    from app.services.card_payment_service import card_payment_service_for  # noqa: PLC0415

    db = SessionLocal()
    try:
        return await card_payment_service_for(db).reconcile()
    finally:
        db.close()
        await shutdown_http()


@celery_app.task(name="app.workers.tasks.card_tasks.reconcile_cards")
def reconcile_cards() -> dict[str, int]:
    counts = asyncio.run(_reconcile_cards())
    if counts:
        log.info("card_reconcile %s", counts)
    return counts
