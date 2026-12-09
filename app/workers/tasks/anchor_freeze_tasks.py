"""Anchor freeze tasks (AML plan Task 5b). See app/services/anchor_freeze_service.py.

- ``sync_anchor_freeze``: queued after every access change commits.
- ``check_anchor_freeze``: queued by the ``account.frozen|unfrozen|closed``
  webhooks; compares and alerts, never changes anything.
- ``reconcile_anchor_freezes``: daily; compares every account that should be,
  or was, frozen by us and repairs a mismatch (alert plus converge).
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

from sqlalchemy import or_

from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import UserAccessState
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import User
from app.db.session import SessionLocal
from app.integrations.anchor.client import shutdown_http
from app.services import anchor_freeze_service as afs
from app.workers.celery_app import celery_app

RECONCILE_BATCH = 500


async def _closing(coro):
    """The shared httpx client is bound to one event loop; close it before the
    task's ``asyncio.run`` loop ends (as anchor_tasks does)."""
    try:
        return await coro
    finally:
        await shutdown_http()


def _client() -> Any:
    from app.integrations.anchor.factory import select_anchor_client  # noqa: PLC0415

    return select_anchor_client()


@celery_app.task(name="app.workers.tasks.anchor_freeze_tasks.sync_anchor_freeze")
def sync_anchor_freeze(user_id: str) -> str | None:
    if not settings.ANCHOR_ENABLED:
        return None
    db = SessionLocal()
    try:
        outcome = asyncio.run(_closing(afs.converge(db, _client(), UUID(user_id))))
        log.info("anchor freeze sync user_id=%s outcome=%s", user_id, outcome.value)
        return outcome.value
    finally:
        db.close()


@celery_app.task(name="app.workers.tasks.anchor_freeze_tasks.check_anchor_freeze")
def check_anchor_freeze(user_id: str) -> bool | None:
    if not settings.ANCHOR_ENABLED:
        return None
    db = SessionLocal()
    try:
        return asyncio.run(_closing(afs.check(db, _client(), UUID(user_id))))
    finally:
        db.close()


def _candidate_page(db, after: UUID | None, limit: int) -> list[UUID]:
    q = (
        db.query(AnchorAccount.user_id)
        .join(User, User.id == AnchorAccount.user_id)
        .filter(AnchorAccount.deposit_account_id.isnot(None))
        .filter(AnchorAccount.status != AnchorAccountStatus.frozen)
        .filter(
            or_(
                User.access_state.in_([UserAccessState.suspended, UserAccessState.closed]),
                AnchorAccount.compliance_frozen_at.isnot(None),
                AnchorAccount.compliance_freeze_error.isnot(None),
            )
        )
    )
    if after is not None:
        q = q.filter(AnchorAccount.user_id > after)
    return [uid for (uid,) in q.order_by(AnchorAccount.user_id).limit(limit).all()]


async def reconcile_impl(db, client: Any) -> dict[str, int]:
    """Check EVERY account that should be frozen by us, or that we froze, or whose
    last attempt failed (keyset pages of ``RECONCILE_BATCH``, so no row is ever
    starved); on a mismatch or a stored failure, converge it."""
    counts = {"checked": 0, "agreed": 0, "repaired": 0, "failed": 0, "unknown": 0}
    after: UUID | None = None
    while True:
        page = _candidate_page(db, after, RECONCILE_BATCH)
        db.commit()  # end the read transaction between pages
        if not page:
            return counts
        after = page[-1]
        for user_id in page:
            counts["checked"] += 1
            try:
                key = await _reconcile_one(db, client, user_id)
            except Exception as exc:  # noqa: BLE001 - one bad row must not stop the rest
                db.rollback()
                log.warning(
                    "anchor freeze reconcile row failed user_id=%s err=%s",
                    user_id,
                    type(exc).__name__,
                )
                key = "failed"
            counts[key] += 1


async def _reconcile_one(db, client: Any, user_id: UUID) -> str:
    had_error = (
        db.query(AnchorAccount.compliance_freeze_error)
        .filter(AnchorAccount.user_id == user_id)
        .scalar()
    )
    agreed = await afs.check(db, client, user_id)
    db.commit()
    if agreed is True and not had_error:
        return "agreed"
    if agreed is None and not had_error:
        return "unknown"
    outcome = await afs.converge(db, client, user_id)
    return "failed" if outcome is afs.FreezeOutcome.failed else "repaired"


@celery_app.task(name="app.workers.tasks.anchor_freeze_tasks.reconcile_anchor_freezes")
def reconcile_anchor_freezes() -> dict[str, int] | None:
    if not settings.ANCHOR_ENABLED:
        return None
    db = SessionLocal()
    try:
        counts = asyncio.run(_closing(reconcile_impl(db, _client())))
        log.info("anchor freeze reconcile %s", counts)
        return counts
    finally:
        db.close()
