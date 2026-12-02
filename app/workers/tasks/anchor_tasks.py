"""Anchor account opening tasks. Arguments are ids only, never PII."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.logger import log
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
