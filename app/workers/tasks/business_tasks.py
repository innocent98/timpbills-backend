"""Business customer tasks (business plan, Tasks B4, B5, B7 and B8).

``sweep_business_kyb``: every 15 minutes, read Anchor's KYB status for the
businesses waiting on it, oldest check first, and move them to match. It
catches a lost webhook, and on staging it is what moves a business at all
(the fake Anchor client sends no webhooks). Nothing runs while
``business_enabled`` is off.

``send_business_to_anchor``: queued by compliance's approval (Task B5) after
it commits, so no request holds a row lock across Anchor calls. The send
claims the business itself (``kyb_send_started_at``) and is safe to run twice;
an Anchor error is retried with back off, then raised to ops.

``reconcile_business_ledgers`` (Task B7): nightly, each business account's
mirror balance against its ledger and against Anchor; a mismatch alerts ops.

``sweep_business_payment_rows`` (Task B8): every minute, merchant QR payments
whose Anchor answer was lost or is still PENDING.

``sync_business_freeze`` / ``sync_business_account`` (Task B6): after the
owner's access changes, or an admin suspends or reactivates, make the business
and its account match. ``reconcile_business_freezes`` repeats it daily.

``run_business_reviews`` (Task B6): daily, recompute risk ratings and open the
periodic reviews that are due.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import TypeVar

from sqlalchemy import nulls_first, or_, select, update
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.business import Business
from app.db.session import SessionLocal
from app.integrations.anchor.business import select_anchor_business_client
from app.integrations.anchor.client import shutdown_http
from app.integrations.anchor.errors import AnchorError
from app.services import business_freeze_service, business_review_service, business_settings
from app.services.business_account_service import BusinessAccountService
from app.services.business_kyb import BusinessKybService, KybCreateUnknown, KybNotReady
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
    """Check every due business; one failing does not stop the others. Then
    open the account of every verified business still without one (Task B7)."""
    if not business_settings.business_enabled(db):
        return 0
    client = select_anchor_business_client(db)
    kyb = BusinessKybService(db, client)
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
    opened = await BusinessAccountService(db, client).open_due()
    if opened:
        log.info("business sweep: accounts opened=%s", opened)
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


SEND_MAX_RETRIES = 3


async def run_kyb_send(
    db: Session, business_id: uuid.UUID, admin_id: uuid.UUID | None = None
) -> str:
    """One send to Anchor. Returns what happened; lets ``AnchorError`` through
    (the business stays ``in_review`` and the next try resumes)."""
    if not business_settings.business_enabled(db):
        return "disabled"
    client = select_anchor_business_client(db)
    kyb = BusinessKybService(db, client)
    try:
        await kyb.send_to_anchor(business_id, admin_id=admin_id, require_approval=True)
    except KybNotReady as exc:
        # Moved on (changes requested, rejected, already sent), not approved
        # this round, a check reopened, or another send is running: nothing
        # to send.
        return f"not_ready:{exc.reason}"
    except KybCreateUnknown:
        return "create_unknown"  # ops already alerted by the service
    # Anchor may answer at once (the fake does): open the account now rather
    # than at the next sweep. A no op unless the business is verified.
    await BusinessAccountService(db, client).open_account(business_id)
    return "sent"


@celery_app.task(
    bind=True,
    name="app.workers.tasks.business_tasks.send_business_to_anchor",
    max_retries=SEND_MAX_RETRIES,
)
def send_business_to_anchor(self, business_id: str, admin_id: str | None = None) -> str:  # type: ignore[no-untyped-def]
    db = SessionLocal()
    try:
        outcome: str = asyncio.run(
            _closing(
                run_kyb_send(db, uuid.UUID(business_id), uuid.UUID(admin_id) if admin_id else None)
            )
        )
        log.info("business kyb send: id=%s outcome=%s", business_id, outcome)
        return outcome
    except AnchorError as exc:
        db.rollback()
        if self.request.retries >= SEND_MAX_RETRIES:
            from app.services.anchor_freeze_service import ops_alert  # noqa: PLC0415

            ops_alert(
                "business_kyb_send_failed",
                None,
                f"business_id={business_id} status={exc.status}: approve again to retry",
            )
            return "failed"
        raise self.retry(countdown=60 * 2**self.request.retries) from None
    finally:
        db.close()


async def reconcile(db: Session) -> dict[str, int]:
    """Nightly business ledger check (Task B7). Runs whatever the switches
    say: an account that exists must stay right even with the framework off."""
    result = await BusinessAccountService(db, select_anchor_business_client(db)).reconcile()
    return {
        "checked": result.checked,
        "ledger_drift": result.ledger_drift,
        "anchor_drift": result.anchor_drift,
        "skipped": result.skipped,
    }


@celery_app.task(name="app.workers.tasks.business_tasks.reconcile_business_ledgers")
def reconcile_business_ledgers() -> dict[str, int]:
    db = SessionLocal()
    try:
        outcome: dict[str, int] = asyncio.run(_closing(reconcile(db)))
        log.info("business ledger reconcile: %s", outcome)
        return outcome
    finally:
        db.close()


async def sweep_payments(db: Session) -> dict[str, int]:
    """Merchant QR payments Anchor has not answered yet (Task B8): lost
    answers, PENDING, and a second look at ones failed as absent. Runs
    whatever the switches say: a payment in flight must still finish. Does
    nothing while no payment is open."""
    from redis.asyncio import Redis  # noqa: PLC0415

    from app.core.config import settings  # noqa: PLC0415
    from app.services.business_payment_service import (  # noqa: PLC0415
        business_payment_service_for,
        sweep_business_payments,
    )

    redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        return await sweep_business_payments(business_payment_service_for(db, redis))
    finally:
        await redis.aclose()


@celery_app.task(name="app.workers.tasks.business_tasks.sweep_business_payment_rows")
def sweep_business_payment_rows() -> dict[str, int]:
    db = SessionLocal()
    try:
        counts: dict[str, int] = asyncio.run(_closing(sweep_payments(db)))
        if counts:
            log.info("business payment sweep: %s", counts)
        return counts
    finally:
        db.close()


async def sync_freezes(db: Session, business_ids: list[uuid.UUID]) -> dict[str, int]:
    """One business failing does not stop the others. Runs whatever the
    switches say: a suspended business stays frozen with the framework off."""
    counts: dict[str, int] = {}
    if not business_ids:
        return counts
    client = select_anchor_business_client(db)
    for business_id in business_ids:
        try:
            outcome = await business_freeze_service.converge(db, client, business_id)
        except Exception as exc:  # noqa: BLE001 (isolate one business)
            db.rollback()
            log.warning(
                "business freeze sync: failed id=%s err=%s", business_id, type(exc).__name__
            )
            outcome = "failed"
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def _run_freeze_sync(pick: Callable[[Session], list[uuid.UUID]]) -> dict[str, int]:
    db = SessionLocal()
    try:
        counts: dict[str, int] = asyncio.run(_closing(sync_freezes(db, pick(db))))
        if counts:
            log.info("business freeze sync: %s", counts)
        return counts
    finally:
        db.close()


@celery_app.task(name="app.workers.tasks.business_tasks.sync_business_freeze")
def sync_business_freeze(user_id: str) -> dict[str, int]:
    return _run_freeze_sync(
        lambda db: business_freeze_service.businesses_of(db, uuid.UUID(user_id))
    )


@celery_app.task(name="app.workers.tasks.business_tasks.sync_business_account")
def sync_business_account(business_id: str) -> dict[str, int]:
    return _run_freeze_sync(lambda _db: [uuid.UUID(business_id)])


@celery_app.task(name="app.workers.tasks.business_tasks.reconcile_business_freezes")
def reconcile_business_freezes() -> dict[str, int]:
    return _run_freeze_sync(business_freeze_service.due_for_converge)


@celery_app.task(name="app.workers.tasks.business_tasks.run_business_reviews")
def run_business_reviews() -> dict[str, int]:
    db = SessionLocal()
    try:
        counts = business_review_service.run_daily(db)
        log.info("business reviews: %s", counts)
        return counts
    finally:
        db.close()
