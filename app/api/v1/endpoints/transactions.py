from datetime import date, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.api.deps import get_db, require_full_auth_gates
from app.core.limiter import limiter, per_user_or_ip
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.schemas.transaction import (
    SpendSummaryResponse,
    TransactionEventsResponse,
    TransactionEventView,
    TransactionListResponse,
    TransactionView,
)
from app.schemas.transfer_reports import ReportRequest, ReportResponse
from app.services.bank_logos import with_bank_logo
from app.services.delivered_items import reveal_meta
from app.services.narration import NoteTooLong
from app.services.pocket_service import history_label
from app.services.spend_categories import category_for
from app.services.spend_summary_service import MAX_DAYS, RangeInvalid, SpendSummaryService
from app.services.transaction_service import TransactionService
from app.services.transfer_report_service import (
    ReportAlreadyOpen,
    ReportTargetNotFound,
    TransferReportService,
    already_open_error,
    note_too_long_error,
    transaction_not_found_error,
)
from app.utils.masking import without_delivered_items, without_internal_meta
from app.utils.responses import success

router = APIRouter(prefix="/transactions", tags=["transactions"])


def _parse_types(values: list[str] | None) -> list[TransactionType] | None:
    """Convert raw ?type= values into TransactionType enums. Unknown values
    raise 400 rather than silently filtering nothing."""
    if not values:
        return None
    out: list[TransactionType] = []
    for v in values:
        try:
            out.append(TransactionType(v))
        except ValueError:
            raise HTTPException(status_code=400, detail={
                "code": "INVALID_TX_TYPE",
                "message": f"Unknown transaction type: {v}",
            })
    return out


def _parse_statuses(values: list[str] | None) -> list[TransactionStatus] | None:
    if not values:
        return None
    out: list[TransactionStatus] = []
    for v in values:
        try:
            out.append(TransactionStatus(v))
        except ValueError:
            raise HTTPException(status_code=400, detail={
                "code": "INVALID_TX_STATUS",
                "message": f"Unknown transaction status: {v}",
            })
    return out


@router.get("", response_model=None)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def list_transactions(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    type: list[str] | None = Query(default=None, description="Filter by type; repeatable"),
    status: list[str] | None = Query(default=None, description="Filter by status; repeatable"),
    date_from: datetime | None = Query(default=None, description="Inclusive lower bound on created_at (ISO 8601)"),
    date_to: datetime | None = Query(default=None, description="Exclusive upper bound on created_at (ISO 8601)"),
):
    types = _parse_types(type)
    statuses = _parse_statuses(status)

    # The balance migration row is an internal record, never customer history.
    q = db.query(Transaction).filter(
        Transaction.user_id == user.id, Transaction.type != TransactionType.migration
    )
    if types:
        q = q.filter(Transaction.type.in_(types))
    if statuses:
        q = q.filter(Transaction.status.in_(statuses))
    if date_from is not None:
        q = q.filter(Transaction.created_at >= date_from)
    if date_to is not None:
        q = q.filter(Transaction.created_at < date_to)

    total = q.count()
    rows = (
        q.order_by(Transaction.created_at.desc())
         .offset(offset).limit(limit).all()
    )
    base = str(request.base_url)
    items = [
        TransactionView(
            reference=t.reference,
            type=t.type.value,
            status=t.status.value,
            amount=t.amount,
            fee=t.fee,
            currency=t.currency,
            created_at=t.created_at,
            category=category_for(t.type, t.category),
            label=history_label(t.type, t.meta),
            meta=with_bank_logo(without_internal_meta(without_delivered_items(t.meta)), base),
        )
        for t in rows
    ]
    body = TransactionListResponse(items=items, total=total)
    return success(body.model_dump(mode="json"), request_id=getattr(request.state, "request_id", None))


@router.get("/summary", response_model=None)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def spend_summary(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
    from_: date = Query(alias="from", description="First day, YYYY-MM-DD (Africa/Lagos)"),
    to: date = Query(description="Last day, inclusive, YYYY-MM-DD (Africa/Lagos)"),
    group: Literal["day", "none"] = Query(default="day"),
):
    """Money in and out for the caller over whole local days, computed over the
    whole range (not a page). Failed and refunded transactions are excluded."""
    try:
        data = SpendSummaryService(db).summarise(user.id, from_, to, with_days=group == "day")
    except RangeInvalid:
        raise HTTPException(status_code=422, detail={
            "code": "INVALID_RANGE",
            "message": f"Choose a range of 1 to {MAX_DAYS} days, with the end date on or after the start.",
        }) from None
    body = SpendSummaryResponse.model_validate(data)
    return success(
        body.model_dump(mode="json", by_alias=True),
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/{reference}", response_model=None)
async def get_transaction(
    reference: str,
    request: Request,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    t = (
        db.query(Transaction)
        .filter(
            Transaction.user_id == user.id,
            Transaction.reference == reference,
            Transaction.type != TransactionType.migration,
        )
        .first()
    )
    if not t:
        raise HTTPException(status_code=404, detail={
            "code": "TRANSACTION_NOT_FOUND", "message": "Transaction not found"
        })
    view = TransactionView(
        reference=t.reference, type=t.type.value, status=t.status.value,
        amount=t.amount, fee=t.fee, currency=t.currency,
        created_at=t.created_at, category=category_for(t.type, t.category),
        label=history_label(t.type, t.meta),
        meta=with_bank_logo(without_internal_meta(reveal_meta(t.meta)), str(request.base_url)),
    )
    return success(view.model_dump(mode="json"), request_id=getattr(request.state, "request_id", None))


@router.get("/{reference}/events", response_model=None)
async def get_transaction_events(
    reference: str,
    request: Request,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    tx = (
        db.query(Transaction)
        .filter(
            Transaction.user_id == user.id,
            Transaction.reference == reference,
            Transaction.type != TransactionType.migration,
        )
        .first()
    )
    if not tx:
        raise HTTPException(status_code=404, detail={
            "code": "TRANSACTION_NOT_FOUND",
            "message": "Transaction not found",
        })

    tx_svc = TransactionService(db=db)
    events = tx_svc.events_for(tx)
    items = [
        TransactionEventView(
            at=e.created_at,
            from_status=e.from_status.value if e.from_status else None,
            to_status=e.to_status.value,
            reason=e.reason,
            context=e.context or {},
        )
        for e in events
    ]
    body = TransactionEventsResponse(items=items)
    return success(
        body.model_dump(mode="json"),
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/{reference}/report", response_model=None, status_code=201)
@limiter.limit("5/hour", key_func=per_user_or_ip)
async def report_transaction(
    reference: str,
    request: Request,
    body: ReportRequest,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    """Report a problem on one of the caller's own P2P transactions (sender or
    recipient side). Moves nothing and holds nothing."""
    try:
        report = TransferReportService(db).report_transaction(
            user, reference, body.reason, body.note
        )
    except ReportTargetNotFound:
        raise transaction_not_found_error() from None
    except ReportAlreadyOpen:
        raise already_open_error() from None
    except NoteTooLong:
        raise note_too_long_error() from None
    data = ReportResponse(id=str(report.id), status=report.status.value).model_dump(mode="json")
    return success(data, request_id=getattr(request.state, "request_id", None))
