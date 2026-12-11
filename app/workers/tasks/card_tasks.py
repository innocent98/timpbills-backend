"""Virtual card background work (plan Task C3 onward).

``sweep_card_creates`` (every 2 minutes) moves ``creating`` cards on: waits
for an unknown fee debit, creates or finds the card at Anchor, activates it,
or after 30 minutes fails it and refunds the fee once.
``sweep_card_transfers`` (every minute) looks up card fundings and moves
back whose answer Anchor has not given yet (C4).
``reconcile_cards`` (daily) compares each card's balance at Anchor with our
transfers and payments and alerts ops on a difference (C5).
``sync_card_freeze`` (after each access change), ``reconcile_card_freezes``
(daily), ``terminate_card`` (when a close begins) and
``sweep_card_terminations`` (every 5 minutes) hold compliance freezes and close
cards (C6). ``admin_unfund_card`` runs an approved admin unfund (C8); the
transfer sweep picks up one the queue lost. Ids and counts only.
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
        sweep_admin_unfunds,
        sweep_card_transfers,
    )

    db = SessionLocal()
    redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        service = card_funding_service_for(db, redis)
        counts = await sweep_card_transfers(service)
        for key, n in (await sweep_admin_unfunds(service)).items():
            counts[key] = counts.get(key, 0) + n
        return counts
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


# ── freeze and close (Task C6) ──────────────────────────────────────────────


async def _sync_freeze(user_id: str) -> str:
    from uuid import UUID  # noqa: PLC0415

    from app.integrations.anchor.client import shutdown_http  # noqa: PLC0415
    from app.services.card_freeze_service import card_freeze_service_for  # noqa: PLC0415

    db = SessionLocal()
    try:
        return await card_freeze_service_for(db).converge(UUID(user_id))
    finally:
        db.close()
        await shutdown_http()


@celery_app.task(name="app.workers.tasks.card_tasks.sync_card_freeze")
def sync_card_freeze(user_id: str) -> str | None:
    """Queued after every access change commits (next to the Anchor account
    freeze sync): hold or lift the card's compliance freeze."""
    if not settings.ANCHOR_ENABLED:
        return None
    outcome = asyncio.run(_sync_freeze(user_id))
    log.info("card freeze sync user_id=%s outcome=%s", user_id, outcome)
    return outcome


async def _reconcile_freezes() -> dict[str, int]:
    from app.integrations.anchor.client import shutdown_http  # noqa: PLC0415
    from app.services.card_freeze_service import (  # noqa: PLC0415
        card_freeze_service_for,
        reconcile,
    )

    db = SessionLocal()
    try:
        return await reconcile(card_freeze_service_for(db))
    finally:
        db.close()
        await shutdown_http()


@celery_app.task(name="app.workers.tasks.card_tasks.reconcile_card_freezes")
def reconcile_card_freezes() -> dict[str, int] | None:
    """Daily: every card that should hold, or holds, a compliance freeze, or
    whose last attempt failed, is converged again (and read back at Anchor)."""
    if not settings.ANCHOR_ENABLED:
        return None
    counts = asyncio.run(_reconcile_freezes())
    if counts:
        log.info("card_freeze_reconcile %s", counts)
    return counts


async def _terminate(card_id: str | None) -> dict[str, int] | str:
    from uuid import UUID  # noqa: PLC0415

    from redis.asyncio import Redis  # noqa: PLC0415

    from app.integrations.anchor.client import shutdown_http  # noqa: PLC0415
    from app.services.card_terminate_service import (  # noqa: PLC0415
        card_terminate_service_for,
        sweep_terminating_cards,
    )

    db = SessionLocal()
    redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        service = card_terminate_service_for(db, redis)
        if card_id is None:
            return await sweep_terminating_cards(service)
        return await service.step(UUID(card_id))
    finally:
        db.close()
        await redis.aclose()
        await shutdown_http()


@celery_app.task(name="app.workers.tasks.card_tasks.terminate_card")
def terminate_card(card_id: str) -> str:
    """One close step for one card, queued when the close begins."""
    outcome = asyncio.run(_terminate(card_id))
    log.info("card_terminate_step card=%s outcome=%s", card_id, outcome)
    return str(outcome)


@celery_app.task(name="app.workers.tasks.card_tasks.sweep_card_terminations")
def sweep_card_terminations() -> dict[str, int]:
    counts = asyncio.run(_terminate(None))
    if counts:
        log.info("card_terminate_sweep %s", counts)
    return counts  # type: ignore[return-value]


# ── an approved admin unfund (Task C8) ──────────────────────────────────────


async def _admin_unfund(card_id: str) -> str:
    from uuid import UUID  # noqa: PLC0415

    from redis.asyncio import Redis  # noqa: PLC0415

    from app.integrations.anchor.client import shutdown_http  # noqa: PLC0415
    from app.services.card_funding_service import card_funding_service_for  # noqa: PLC0415

    db = SessionLocal()
    redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        row = await card_funding_service_for(db, redis).unfund_for_admin(UUID(card_id))
        return row.status if row is not None else "nothing"
    finally:
        db.close()
        await redis.aclose()
        await shutdown_http()


@celery_app.task(name="app.workers.tasks.card_tasks.admin_unfund_card")
def admin_unfund_card(card_id: str) -> str:
    """Queued after a ``card.unfund`` approval commits. A failure leaves the
    marker on the card; the transfer sweep tries again within a minute."""
    try:
        outcome = asyncio.run(_admin_unfund(card_id))
    except Exception as exc:  # noqa: BLE001 - the sweep retries
        log.warning("card_admin_unfund_deferred card=%s err=%s", card_id, type(exc).__name__)
        return "deferred"
    log.info("card_admin_unfund card=%s outcome=%s", card_id, outcome)
    return outcome
