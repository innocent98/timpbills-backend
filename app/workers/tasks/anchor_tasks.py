"""Anchor account opening tasks. Arguments are ids only, never PII."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.session import SessionLocal
from app.services.anchor_account_service import AnchorAccountNotFound, AnchorAccountService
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


@celery_app.task(name="app.workers.tasks.anchor_tasks.open_anchor_account")
def open_anchor_account(user_id: str) -> str | None:
    from app.integrations.anchor.factory import select_anchor_client

    db = SessionLocal()
    try:
        return asyncio.run(open_anchor_account_impl(db, UUID(user_id), select_anchor_client()))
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
            AnchorAccount.status.in_(_SWEEP_STATUSES),
            AnchorAccount.updated_at < now - timedelta(seconds=_SWEEP_MIN_AGE_SECONDS),
            or_(AnchorAccount.next_attempt_at.is_(None), AnchorAccount.next_attempt_at <= now),
            or_(AnchorAccount.lease_until.is_(None), AnchorAccount.lease_until <= now),
        )
        .order_by(AnchorAccount.updated_at.asc())
        .limit(_SWEEP_LIMIT)
        .all()
    )
    user_ids = [r[0] for r in rows]
    advanced = 0
    for user_id in user_ids:
        try:
            with session_scope() as session:
                await service_for(session).advance(user_id)
            advanced += 1
        except Exception:
            log.exception("sweep_anchor_accounts: advance failed user_id=%s", user_id)
    return advanced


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

    client = select_anchor_client()
    with _session_scope() as db:
        return asyncio.run(
            sweep_anchor_accounts_impl(
                db, _session_scope, lambda s: AnchorAccountService(s, client)
            )
        )
