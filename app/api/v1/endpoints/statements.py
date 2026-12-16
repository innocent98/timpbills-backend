"""/statements: month list and the CSV / PDF download of the caller's own history."""

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session

from app.api.deps import get_db, require_full_auth_gates
from app.core.limiter import limiter, per_user_or_ip
from app.db.models.user import User
from app.services.statement_service import (
    MAX_DAYS,
    MAX_ROWS,
    RangeInvalid,
    StatementService,
    StatementTooLarge,
)
from app.utils.responses import success

router = APIRouter(prefix="/statements", tags=["statements"])


@router.get("", response_model=None, status_code=200)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def list_statements(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    """Months the caller can download, newest first (the running month is
    ``ready: false``: partial). Use ``from``/``to`` with ``/statements/download``."""
    data = {"statements": StatementService(db).months(user.id)}
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.get("/download", response_model=None)
@limiter.limit("10/hour", key_func=per_user_or_ip)
async def download_statement(
    request: Request,
    from_: date = Query(alias="from", description="First day, YYYY-MM-DD (Africa/Lagos)"),
    to: date = Query(description="Last day, inclusive, YYYY-MM-DD (Africa/Lagos)"),
    format: Literal["csv", "pdf"] = Query(),  # noqa: A002
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    """The caller's own transactions for the range as a file. Generated on the
    fly, never stored; at most 366 days and 5000 rows."""
    svc = StatementService(db)
    try:
        pairs = svc.rows(user.id, from_, to)
    except RangeInvalid:
        raise HTTPException(status_code=422, detail={
            "code": "INVALID_RANGE",
            "message": f"Choose a range of 1 to {MAX_DAYS} days, with the end date on or after the start.",
        }) from None
    except StatementTooLarge:
        raise HTTPException(status_code=422, detail={
            "code": "STATEMENT_TOO_LARGE",
            "message": f"That period has more than {MAX_ROWS} transactions. Choose a shorter period.",
        }) from None
    if format == "csv":
        content, media = svc.csv(pairs), "text/csv; charset=utf-8"
    else:
        content, media = svc.pdf(user, pairs, from_, to), "application/pdf"
    name = f"timpbills-statement-{from_.isoformat()}-to-{to.isoformat()}.{format}"
    return Response(
        content=content,
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
