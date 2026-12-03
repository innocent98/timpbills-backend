"""Anchor account opening tasks. Arguments are ids only, never PII."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, not_, or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import User
from app.db.session import SessionLocal
from app.integrations.anchor.client import shutdown_http
from app.services.anchor_account_service import (
    BACKOFF_MINUTES,
    AnchorAccountNotFound,
    AnchorAccountService,
)
from app.workers.celery_app import celery_app

_MAX_ADVANCES = 6


async def open_anchor_account_impl(db: Session, user_id: UUID, client: Any) -> str:
    """Advance the user's Anchor account until its status stops changing
    (at most `_MAX_ADVANCES` calls). Returns the final status value."""
    svc = AnchorAccountService(db, client)
    previous = None
    acct = None
    for _ in range(_MAX_ADVANCES):
        acct = await svc.advance(user_id)
        if acct.status == previous:
            break
        previous = acct.status
    assert acct is not None
    return str(acct.status.value)


async def _open_then_close(db: Session, user_id: UUID, client: Any) -> str:
    """The shared httpx client is bound to one event loop, and every task run
    gets a fresh `asyncio.run` loop, so close it before the loop ends."""
    try:
        return await open_anchor_account_impl(db, user_id, client)
    finally:
        await shutdown_http()


@celery_app.task(name="app.workers.tasks.anchor_tasks.open_anchor_account")
def open_anchor_account(user_id: str) -> str | None:
    from app.integrations.anchor.factory import select_anchor_client

    if not settings.ANCHOR_ENABLED:
        log.info("open_anchor_account: ANCHOR_ENABLED is off, skipping user_id=%s", user_id)
        return None
    db = SessionLocal()
    try:
        return asyncio.run(_open_then_close(db, UUID(user_id), select_anchor_client()))
    except AnchorAccountNotFound:
        log.warning("open_anchor_account: no anchor account row user_id=%s", user_id)
        return None
    finally:
        db.close()


_SWEEP_STATUSES = (
    AnchorAccountStatus.customer_pending,
    AnchorAccountStatus.kyc_pending,
    AnchorAccountStatus.kyc_error,
    AnchorAccountStatus.account_pending,
    AnchorAccountStatus.number_pending,
)
_SWEEP_MIN_AGE_SECONDS = 60
_SWEEP_LIMIT = 50


async def sweep_anchor_accounts_impl(
    db: Session,
    session_scope: Callable[[], AbstractContextManager[Session]],
    service_for: Callable[[Session], Any],
) -> int:
    """Advance stale in-flight rows (oldest first, max 50), one session each.

    Skips rows inside their backoff (`next_attempt_at`) or held by a lease.
    Returns the number of rows advanced."""
    now = datetime.now(UTC)
    rows = (
        db.query(AnchorAccount.user_id)
        .filter(
            or_(
                AnchorAccount.status.in_(_SWEEP_STATUSES),
                # Verified but the enqueue was lost: the BVN is stored, the
                # row never left awaiting_bvn.
                and_(
                    AnchorAccount.status == AnchorAccountStatus.awaiting_bvn,
                    AnchorAccount.user_id.in_(
                        select(User.id).where(User.bvn_ciphertext.isnot(None))
                    ),
                ),
            ),
            # Permanently stuck rows (backoff used up, needs ops) and rows of
            # closed or closing users are never advanced; left in, they sit at
            # the head of the oldest-first queue forever and starve live rows.
            not_(
                and_(
                    AnchorAccount.status == AnchorAccountStatus.kyc_error,
                    AnchorAccount.attempts > len(BACKOFF_MINUTES),
                )
            ),
            AnchorAccount.user_id.in_(
                select(User.id).where(User.deleted_at.is_(None), User.anonymized_at.is_(None))
            ),
            AnchorAccount.updated_at < now - timedelta(seconds=_SWEEP_MIN_AGE_SECONDS),
            or_(AnchorAccount.next_attempt_at.is_(None), AnchorAccount.next_attempt_at <= now),
            or_(AnchorAccount.lease_until.is_(None), AnchorAccount.lease_until <= now),
        )
        .order_by(AnchorAccount.updated_at.asc())
        .limit(_SWEEP_LIMIT)
        .all()
    )
    user_ids = [r[0] for r in rows]
    db.rollback()  # end the read transaction; the loop uses its own sessions
    advanced = 0
    for user_id in user_ids:
        try:
            with session_scope() as session:
                await service_for(session).advance(user_id)
            advanced += 1
        except Exception:
            log.exception("sweep_anchor_accounts: advance failed user_id=%s", user_id)
    return advanced


async def _sweep_then_close(
    db: Session,
    session_scope: Callable[[], AbstractContextManager[Session]],
    service_for: Callable[[Session], Any],
) -> int:
    try:
        return await sweep_anchor_accounts_impl(db, session_scope, service_for)
    finally:
        await shutdown_http()


@contextmanager
def _session_scope() -> Iterator[Session]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@celery_app.task(name="app.workers.tasks.anchor_tasks.sweep_anchor_accounts")
def sweep_anchor_accounts() -> int:
    from app.integrations.anchor.factory import select_anchor_client

    if not settings.ANCHOR_ENABLED:
        return 0
    client = select_anchor_client()
    with _session_scope() as db:
        return asyncio.run(
            _sweep_then_close(db, _session_scope, lambda s: AnchorAccountService(s, client))
        )


_REPLAY_MIN_AGE_SECONDS = 60
_REPLAY_LIMIT = 50


async def replay_anchor_events_impl(
    session_scope: Callable[[], AbstractContextManager[Session]],
) -> int:
    """Re-run stored, unprocessed money events (oldest first, max 50), each in
    its own session, from the stored scrubbed ``raw`` (the transfer id survives
    scrubbing). Returns the number of rows that became processed."""
    from app.api.v1.endpoints.webhooks import ANCHOR_MAX_ATTEMPTS, _anchor_dispatch
    from app.db.models.webhook_event import WebhookEvent
    from app.services.anchor_events import ANCHOR_MONEY_EVENT_TYPES, anchor_credit_source

    cutoff = datetime.now(UTC) - timedelta(seconds=_REPLAY_MIN_AGE_SECONDS)
    with session_scope() as db:
        ids = [
            r[0]
            for r in db.query(WebhookEvent.id)
            .filter(
                WebhookEvent.provider == "anchor",
                WebhookEvent.processed.is_(False),
                WebhookEvent.event_type.in_(ANCHOR_MONEY_EVENT_TYPES),
                WebhookEvent.created_at < cutoff,
                WebhookEvent.attempts < ANCHOR_MAX_ATTEMPTS,
            )
            .order_by(WebhookEvent.created_at.asc())
            .limit(_REPLAY_LIMIT)
            .all()
        ]
    done = 0
    for event_id in ids:
        try:
            with session_scope() as db:
                we = db.get(WebhookEvent, event_id)
                if we is None or we.processed:
                    continue
                token = anchor_credit_source.set("replay")
                try:
                    await _anchor_dispatch(db, we, str(we.event_type), dict(we.raw))
                finally:
                    anchor_credit_source.reset(token)
                db.refresh(we)
                if we.processed:
                    done += 1
        except Exception:
            log.exception("replay_anchor_events: failed event_id=%s", event_id)
    return done


async def _replay_then_close(
    session_scope: Callable[[], AbstractContextManager[Session]],
) -> int:
    try:
        return await replay_anchor_events_impl(session_scope)
    finally:
        await shutdown_http()


@celery_app.task(name="app.workers.tasks.anchor_tasks.replay_anchor_events")
def replay_anchor_events() -> int:
    if not settings.ANCHOR_ENABLED:
        return 0
    return asyncio.run(_replay_then_close(_session_scope))
