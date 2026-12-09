"""Admin audit log read endpoints (AML plan, Task 1).

``GET /admin/audit-log`` lists rows (newest first) and ``GET
/admin/audit-log/verify`` recomputes the hash chain. Read only: nothing in the
application can write, edit or delete a row except ``AdminAuditService.record``
(and on Postgres a trigger rejects every UPDATE, DELETE and TRUNCATE).
"""
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.deps import get_db, require_permission
from app.core.limiter import limiter
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminUser
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_permissions import has_permission
from app.utils.responses import success

router = APIRouter(prefix="/admin", tags=["admin-audit"])


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _item(r: AdminAuditLog) -> dict:
    return {
        "id": r.id,
        "occurred_at": _iso(r.occurred_at),
        "actor": (
            {"id": str(r.actor_admin_id), "email": r.actor_email, "role": r.actor_role}
            if r.actor_admin_id is not None
            else None
        ),
        "action": r.action,
        "target_type": r.target_type,
        "target_id": r.target_id,
        "before": r.before,
        "after": r.after,
        "reason": r.reason,
        "approval_id": str(r.approval_id) if r.approval_id else None,
        "ip_address": r.ip_address,
        "user_agent": r.user_agent,
        "request_id": r.request_id,
        "prev_hash": r.prev_hash,
        "row_hash": r.row_hash,
    }


@router.get("/audit-log", response_model=None)
async def admin_audit_log_list(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("audit.view_own"))],
    db: Annotated[Session, Depends(get_db)],
    actor: str | None = Query(default=None, description="admin id"),
    action: str | None = Query(default=None),
    target_type: str | None = Query(default=None),
    target_id: str | None = Query(default=None),
    from_: datetime | None = Query(default=None, alias="from"),
    to: datetime | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    """Audit rows, newest first. Admins without ``audit.view`` (support, finance)
    see only rows where they are the actor. All filters are exact-match except the
    ``from`` / ``to`` time bounds (inclusive). A malformed ``actor`` is 400
    ``INVALID_FILTER``."""
    q = db.query(AdminAuditLog)
    if not has_permission(admin.role, "audit.view"):
        # Everyone sees their own actions; only audit.view sees the whole log.
        # Any other actor filter is ignored for them.
        q = q.filter(AdminAuditLog.actor_admin_id == admin.id)
        actor = None
    if actor is not None:
        try:
            q = q.filter(AdminAuditLog.actor_admin_id == UUID(actor))
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail={"code": "INVALID_FILTER", "message": "actor must be an admin id"},
            ) from None
    if action:
        q = q.filter(AdminAuditLog.action == action)
    if target_type:
        q = q.filter(AdminAuditLog.target_type == target_type)
    if target_id:
        q = q.filter(AdminAuditLog.target_id == target_id)
    if from_ is not None:
        q = q.filter(AdminAuditLog.occurred_at >= from_)
    if to is not None:
        q = q.filter(AdminAuditLog.occurred_at <= to)
    total = q.with_entities(func.count(AdminAuditLog.id)).scalar() or 0
    rows = q.order_by(AdminAuditLog.id.desc()).limit(limit).offset(offset).all()
    return success(
        {"items": [_item(r) for r in rows], "total": total, "limit": limit, "offset": offset},
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/audit-log/verify", response_model=None)
@limiter.limit("6/minute")
async def admin_audit_log_verify(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("audit.view"))],
    db: Annotated[Session, Depends(get_db)],
    limit: int = Query(default=10_000, ge=1, le=1_000_000),
):
    """Recompute the hash chain over the most recent ``limit`` rows (default
    10,000; raise it to cover more history, 6 calls a minute).
    Reports the first broken row: an edited row, or the row after a deleted
    one."""
    rep = AdminAuditService.verify_chain(db, limit=limit)
    return success(
        {"ok": rep.ok, "first_break_id": rep.first_break_id, "checked": rep.checked},
        request_id=getattr(request.state, "request_id", None),
    )
