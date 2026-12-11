"""Admin holds (AML plan Task 6b, section 4.2).

* Payment holds (``payments.hold``): the queue of payments the transaction
  gate paused, and the reviewer's release or block. A standing payment review
  on a user (``POST /admin/holds``) is what makes the gate hold today; AML
  rules (Task 7) and the watch list (Task 10) add more sources later.
* Wallet holds (``funds.hold``): reserve part of a wallet's balance.

Every write needs a fresh second factor (step-up), takes a reason, and records
an audit row in the same transaction. The customer gets a neutral message
after the commit unless ``notify`` is false (wallet holds need a written reason
for that, N5); a message never says why (tipping off).
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import false
from sqlalchemy.orm import Session

from app.api.deps import (
    get_anchor_money_service,
    get_db,
    require_admin,
    require_admin_csrf,
    require_permission,
    require_step_up,
)
from app.db.models.admin_user import AdminUser
from app.db.models.transaction_hold import PaymentReview, TransactionHold
from app.db.models.wallet_hold import WalletHold
from app.services.admin_permissions import has_permission
from app.services.anchor_money_service import AnchorMoneyService, _LockBusy, _LockUnavailable
from app.services.payment_hold_service import (
    PaymentHoldService,
    find_hold,
    payment_hold_dict,
    review_dict,
)
from app.services.wallet_hold_service import (
    HOLD_REASON_CODES,
    WalletHoldError,
    WalletHoldService,
    hold_dict,
    is_active,
    notify_user,
)
from app.utils.responses import success

router = APIRouter(prefix="/admin", tags=["admin-holds"])

_WRITE_DEPS = [Depends(require_admin), Depends(require_admin_csrf)]
_PAGE_MAX = 100


def _rid(request: Request):
    return getattr(request.state, "request_id", None)


def _http(exc: WalletHoldError) -> HTTPException:
    detail: dict = {"code": exc.code, "message": exc.message}
    if exc.details:
        detail["details"] = exc.details
    return HTTPException(status_code=exc.status, detail=detail)


def _uuid_or_404(raw: str, code: str, message: str) -> UUID:
    try:
        return UUID(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=404, detail={"code": code, "message": message}) from None


def _bad_filter(name: str) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={"code": "INVALID_FILTER", "message": f"Invalid {name}", "details": {"field": name}},
    )


# ── bodies ────────────────────────────────────────────────────────────────


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=1000)
    notify: bool = True


class PaymentReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID
    min_amount: Decimal | None = None
    reason_code: str = Field(max_length=32)
    note: str | None = Field(default=None, max_length=1000)
    ends_at: datetime | None = None
    case_id: UUID | None = None


class EndRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=1000)


class WalletHoldRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID
    amount: Decimal
    reason_code: str = Field(max_length=32)
    note: str | None = Field(default=None, max_length=1000)
    notify: bool = True
    notify_off_reason: str | None = Field(default=None, max_length=1000)
    expires_at: datetime | None = None
    case_id: UUID | None = None


# ── the queue ─────────────────────────────────────────────────────────────


@router.get("/holds", response_model=None)
async def list_holds(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("payments.hold"))],
    db: Annotated[Session, Depends(get_db)],
    kind: Literal["payment", "wallet", "all"] = "all",
    status: str | None = Query(default=None, max_length=16),
    user_id: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=50, ge=1, le=_PAGE_MAX),
):
    """Payment holds and wallet holds in one queue, newest first. ``status``:
    payment holds ``pending|released|blocked``, wallet holds
    ``active|released|expired``. Wallet holds are listed only to roles that
    hold ``funds.hold``."""
    uid = None
    if user_id:
        try:
            uid = UUID(user_id)
        except ValueError:
            raise _bad_filter("user_id") from None
    now = datetime.now(UTC)
    items: list[dict] = []
    if kind in ("payment", "all"):
        if (
            status is not None
            and status not in ("pending", "released", "blocked")
            and kind == "payment"
        ):
            raise _bad_filter("status")
        q = db.query(TransactionHold)
        if uid:
            q = q.filter(TransactionHold.user_id == uid)
        if status in ("pending", "released", "blocked"):
            q = q.filter(TransactionHold.status == status)
        elif status is not None:
            q = q.filter(false())
        items += [
            payment_hold_dict(h, now=now)
            for h in q.order_by(TransactionHold.created_at.desc()).limit(limit).all()
        ]
    if kind in ("wallet", "all") and has_permission(admin.role, "funds.hold"):
        if (
            status is not None
            and status not in ("active", "released", "expired")
            and kind == "wallet"
        ):
            raise _bad_filter("status")
        q = db.query(WalletHold)
        if uid:
            q = q.filter(WalletHold.user_id == uid)
        if status == "released":
            q = q.filter(WalletHold.released_at.isnot(None))
        rows = q.order_by(WalletHold.created_at.desc()).limit(limit * 2 if status else limit).all()
        wallet_items = [hold_dict(h, now=now) for h in rows]
        if status is not None:
            wallet_items = [w for w in wallet_items if w["status"] == status]
        items += wallet_items[:limit]
    items.sort(key=lambda i: i["created_at"] or "", reverse=True)
    pending = db.query(TransactionHold).filter(TransactionHold.status == "pending").count()
    return success(
        {"items": items[:limit], "pending_payment_holds": pending},
        request_id=_rid(request),
    )


@router.get("/holds/{hold_ref}", response_model=None)
async def get_hold(
    hold_ref: str,
    request: Request,
    _admin: Annotated[AdminUser, Depends(require_permission("payments.hold"))],
    db: Annotated[Session, Depends(get_db)],
):
    """One payment hold by id or ``HLD`` reference."""
    try:
        hold = find_hold(db, hold_ref[:40])
    except WalletHoldError as exc:
        raise _http(exc) from exc
    return success(payment_hold_dict(hold), request_id=_rid(request))


async def _decide(
    action: str,
    hold_ref: str,
    body: DecisionRequest,
    request: Request,
    admin: AdminUser,
    db: Session,
):
    fn = PaymentHoldService.release if action == "release" else PaymentHoldService.block
    try:
        hold = fn(
            db,
            actor=admin,
            ref=hold_ref[:40],
            reason=body.reason,
            notify=body.notify,
            request=request,
        )
        db.commit()
    except WalletHoldError as exc:
        db.rollback()
        raise _http(exc) from exc
    if body.notify:
        notify_user(
            db, hold.user_id, "transfer_released" if action == "release" else "transfer_blocked"
        )
    return success(payment_hold_dict(hold), request_id=_rid(request))


@router.post("/holds/{hold_ref}/release", response_model=None, dependencies=_WRITE_DEPS)
async def release_hold(
    hold_ref: str,
    body: DecisionRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("payments.hold"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
):
    """Let exactly this payment (user, rail, amount, recipient) through once
    within 24 hours. Nothing is sent: the customer sends it again with their
    PIN."""
    return await _decide("release", hold_ref, body, request, admin, db)


@router.post("/holds/{hold_ref}/block", response_model=None, dependencies=_WRITE_DEPS)
async def block_hold(
    hold_ref: str,
    body: DecisionRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("payments.hold"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
):
    """Close the hold as blocked. The same payment is refused for 24 hours;
    the customer is told only that it cannot be completed."""
    return await _decide("block", hold_ref, body, request, admin, db)


# ── standing payment reviews ──────────────────────────────────────────────


@router.post("/holds", response_model=None, status_code=201, dependencies=_WRITE_DEPS)
async def place_payment_review(
    body: PaymentReviewRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("payments.hold"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
):
    """Hold this user's outgoing payments of at least ``min_amount`` (all of
    them when omitted) for review until ``ends_at`` (at most 90 days) or until
    ended. Each payment the gate pauses appears in the queue."""
    try:
        review = PaymentHoldService.place_review(
            db,
            actor=admin,
            user_id=body.user_id,
            min_amount=body.min_amount,
            reason_code=body.reason_code,
            note=body.note,
            ends_at=body.ends_at,
            case_id=body.case_id,
            request=request,
        )
        db.commit()
    except WalletHoldError as exc:
        db.rollback()
        raise _http(exc) from exc
    return success(review_dict(review), request_id=_rid(request))


@router.get("/payment-reviews", response_model=None)
async def list_payment_reviews(
    request: Request,
    _admin: Annotated[AdminUser, Depends(require_permission("payments.hold"))],
    db: Annotated[Session, Depends(get_db)],
    user_id: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=50, ge=1, le=_PAGE_MAX),
):
    q = db.query(PaymentReview)
    if user_id:
        try:
            q = q.filter(PaymentReview.user_id == UUID(user_id))
        except ValueError:
            raise _bad_filter("user_id") from None
    rows = q.order_by(PaymentReview.created_at.desc()).limit(limit).all()
    return success(
        {"items": [review_dict(r) for r in rows], "reason_codes": list(HOLD_REASON_CODES)},
        request_id=_rid(request),
    )


@router.post("/payment-reviews/{review_id}/end", response_model=None, dependencies=_WRITE_DEPS)
async def end_payment_review(
    review_id: str,
    body: EndRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("payments.hold"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
):
    """End a standing review. Payments already held stay in the queue."""
    rid = _uuid_or_404(review_id, "REVIEW_NOT_FOUND", "Payment review not found")
    try:
        review = PaymentHoldService.end_review(
            db,
            actor=admin,
            review_id=rid,
            reason=body.reason,
            request=request,
        )
        db.commit()
    except WalletHoldError as exc:
        db.rollback()
        raise _http(exc) from exc
    return success(review_dict(review), request_id=_rid(request))


# ── wallet holds ──────────────────────────────────────────────────────────


@router.get("/wallet-holds", response_model=None)
async def list_wallet_holds(
    request: Request,
    _admin: Annotated[AdminUser, Depends(require_permission("funds.hold"))],
    db: Annotated[Session, Depends(get_db)],
    user_id: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=50, ge=1, le=_PAGE_MAX),
):
    q = db.query(WalletHold)
    if user_id:
        try:
            q = q.filter(WalletHold.user_id == UUID(user_id))
        except ValueError:
            raise _bad_filter("user_id") from None
    now = datetime.now(UTC)
    rows = q.order_by(WalletHold.created_at.desc()).limit(limit).all()
    return success(
        {
            "items": [hold_dict(h, now=now) for h in rows],
            "active_total": str(
                sum(
                    (Decimal(h.amount) for h in rows if is_active(h, now)), Decimal("0.00")
                ).quantize(Decimal("0.01"))
            )
            if user_id
            else None,
            "reason_codes": list(HOLD_REASON_CODES),
        },
        request_id=_rid(request),
    )


@router.post("/wallet-holds", response_model=None, status_code=201, dependencies=_WRITE_DEPS)
async def place_wallet_hold(
    body: WalletHoldRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("funds.hold"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
    money: Annotated[AnchorMoneyService, Depends(get_anchor_money_service)],
):
    """Reserve part of the user's balance. Refused when the amount is more than
    the balance not yet held (409 ``HOLD_EXCEEDS_BALANCE`` with ``holdable``),
    and while one of the user's payments is in flight (409
    ``PAYMENT_IN_PROGRESS``: try again in a moment)."""
    try:
        async with money.money_lock(body.user_id):
            hold = WalletHoldService.place(
                db,
                actor=admin,
                user_id=body.user_id,
                amount=body.amount,
                reason_code=body.reason_code,
                note=body.note,
                notify=body.notify,
                notify_off_reason=body.notify_off_reason,
                expires_at=body.expires_at,
                case_id=body.case_id,
                request=request,
            )
            db.commit()
    except WalletHoldError as exc:
        db.rollback()
        raise _http(exc) from exc
    except _LockBusy:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "PAYMENT_IN_PROGRESS",
                "message": "A payment by this user is in progress. Try again in a moment.",
            },
        ) from None
    except _LockUnavailable:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "HOLD_UNAVAILABLE",
                "message": "Holds are unavailable for a moment. Try again.",
            },
        ) from None
    if hold.notify:
        notify_user(db, hold.user_id, "funds_on_hold")
    return success(hold_dict(hold), request_id=_rid(request))


@router.delete("/wallet-holds/{hold_id}", response_model=None, dependencies=_WRITE_DEPS)
async def release_wallet_hold(
    hold_id: str,
    body: EndRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("funds.hold"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
):
    """Release a wallet hold (the money becomes spendable). JSON body with a
    ``reason``."""
    hid = _uuid_or_404(hold_id, "HOLD_NOT_FOUND", "Hold not found")
    try:
        hold = WalletHoldService.release(
            db, actor=admin, hold_id=hid, reason=body.reason, request=request
        )
        db.commit()
    except WalletHoldError as exc:
        db.rollback()
        raise _http(exc) from exc
    if hold.notify:
        notify_user(db, hold.user_id, "funds_hold_released")
    return success(hold_dict(hold), request_id=_rid(request))
