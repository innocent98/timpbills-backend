"""/notifications: the caller's in-app inbox (UI gap 16).

Rows are written when a user-facing notification is dispatched (same title and
body as the push). Newest first, keyset cursor paging, unread badge count,
mark one or all read. Only the caller's own rows are ever visible.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.api.deps import get_db, require_full_auth_gates
from app.core.limiter import limiter, per_user_or_ip
from app.db.models.user import User
from app.schemas.notifications import (
    InboxNotificationOut,
    InboxPage,
    MarkedAllRead,
    MarkedRead,
    UnreadCount,
)
from app.services.inbox_service import CursorInvalid, InboxService
from app.utils.responses import success

router = APIRouter(prefix="/notifications", tags=["notifications"])

_NOT_FOUND = HTTPException(
    status_code=404,
    detail={"code": "NOTIFICATION_NOT_FOUND", "message": "Notification not found."},
)


def _rid(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


@router.get("", response_model=None, status_code=200)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def list_notifications(
    request: Request,
    limit: int = Query(default=20, ge=1, le=50),
    cursor: str | None = Query(default=None, max_length=200),
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    """Newest first. Pass ``next_cursor`` back as ``cursor`` for the next page;
    ``next_cursor`` is null on the last page."""
    svc = InboxService(db)
    try:
        rows, next_cursor = svc.page(user.id, limit=limit, cursor=cursor)
    except CursorInvalid:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_CURSOR",
                "message": "This list is out of date. Pull to refresh.",
            },
        ) from None
    data = InboxPage(
        notifications=[InboxNotificationOut.of(r) for r in rows],
        unread_count=svc.unread_count(user.id),
        next_cursor=next_cursor,
    )
    return success(data.model_dump(mode="json"), request_id=_rid(request))


@router.get("/unread-count", response_model=None, status_code=200)
@limiter.limit("120/minute", key_func=per_user_or_ip)
async def unread_count(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    """The bell badge number."""
    data = UnreadCount(unread_count=InboxService(db).unread_count(user.id))
    return success(data.model_dump(mode="json"), request_id=_rid(request))


@router.post("/read-all", response_model=None, status_code=200)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def mark_all_read(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    svc = InboxService(db)
    marked = svc.mark_all_read(user.id)
    data = MarkedAllRead(marked=marked, unread_count=svc.unread_count(user.id))
    return success(data.model_dump(mode="json"), request_id=_rid(request))


@router.post("/{notification_id}/read", response_model=None, status_code=200)
@limiter.limit("120/minute", key_func=per_user_or_ip)
async def mark_read(
    request: Request,
    notification_id: str,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    """Idempotent: reading twice keeps the first ``read_at``. A foreign,
    unknown or malformed id is the same 404."""
    try:
        ident = UUID(notification_id)
    except ValueError:
        raise _NOT_FOUND from None
    svc = InboxService(db)
    row = svc.mark_read(user.id, ident)
    if row is None:
        raise _NOT_FOUND
    data = MarkedRead(
        notification=InboxNotificationOut.of(row), unread_count=svc.unread_count(user.id)
    )
    return success(data.model_dump(mode="json"), request_id=_rid(request))
