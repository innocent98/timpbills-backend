"""Business customer tasks (business plan, Task B4).

``sweep_business_kyb``: every 15 minutes, read Anchor's KYB status for the
businesses waiting on it, oldest check first, and move them to match. It
catches a lost webhook, and on staging it is what moves a business at all
(the fake Anchor client sends no webhooks). Nothing runs while
``business_enabled`` is off.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from typing import TypeVar

from sqlalchemy import nulls_first, or_, select, update
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.business import Business
from app.db.session import SessionLocal
from app.integrations.anchor.business import select_anchor_business_client
from app.integrations.anchor.client import shutdown_http
from app.services import business_settings
from app.services.business_kyb import BusinessKybService
from app.services.business_state import KYB_IN_FLIGHT
from app.workers.celery_app import celery_app

SWEEP_BATCH = 50
# A business read this recently (by a webhook or the last sweep) waits.
RECHECK_AFTER = timedelta(minutes=10)


def due_for_kyb_check(db: Session, *, now: datetime | None = None) -> list[uuid.UUID]:
    cutoff = (now or datetime.now(UTC)) - RECHECK_AFTER
    return list(
        db.execute(
            select(Business.id)
            .where(Business.status.in_([s.value for s in KYB_IN_FLIGHT]))
            .where(Business.anchor_customer_id.is_not(None))
            .where(or_(Business.kyb_checked_at.is_(None), Business.kyb_checked_at < cutoff))
            .order_by(nulls_first(Business.kyb_checked_at.asc()))
            .limit(SWEEP_BATCH)
        ).scalars()
    )


async def sweep(db: Session) -> int:
    """Check every due business; one failing does not stop the others."""
    if not business_settings.business_enabled(db):
        return 0
    kyb = BusinessKybService(db, select_anchor_business_client(db))
    checked = 0
    for business_id in due_for_kyb_check(db):
        try:
            await kyb.apply_kyb_status(business_id)
            checked += 1
        except Exception as exc:  # noqa: BLE001 (isolate one business)
            db.rollback()
            log.warning("business kyb sweep: failed id=%s err=%s", business_id, type(exc).__name__)
            # Back of the queue: a business that always fails must not keep
            # the head of every batch and starve the rest.
            db.execute(
                update(Business)
                .where(Business.id == business_id)
                .values(kyb_checked_at=datetime.now(UTC))
            )
            db.commit()
    return checked


_T = TypeVar("_T")


async def _closing(coro: Awaitable[_T]) -> _T:
    try:
        return await coro
    finally:
        await shutdown_http()


@celery_app.task(name="app.workers.tasks.business_tasks.sweep_business_kyb")
def sweep_business_kyb() -> int:
    db = SessionLocal()
    try:
        checked: int = asyncio.run(_closing(sweep(db)))
        if checked:
            log.info("business kyb sweep: checked=%s", checked)
        return checked
    finally:
        db.close()
