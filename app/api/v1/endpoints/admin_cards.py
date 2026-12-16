"""Admin routes for virtual cards (plan Task C8).

| Route | Permission |
|---|---|
| ``GET /admin/users/{user_id}/cards`` | ``cards.read`` (why a card is held: ``cards.freeze`` only) |
| ``POST /admin/cards/{card_id}/compliance-freeze`` and ``/compliance-unfreeze`` | ``cards.freeze`` + step up |
| ``POST /admin/cards/{card_id}/unfund`` | ``funds.hold`` + step up; **202** with a ``card.unfund`` approval |
| ``GET /admin/card-payment-reports`` | ``cards.read`` |
| ``PATCH /admin/card-payment-reports/{report_id}`` | ``reports.resolve`` |

Every write records an audit row in the same transaction as the change.
"""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import (
    get_db,
    require_admin,
    require_admin_csrf,
    require_permission,
    require_step_up,
)
from app.db.models.admin_user import AdminUser
from app.db.models.card import Card
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.card_admin_service import (
    CardAdminError,
    admin_card_view,
    compliance_freeze,
    compliance_unfreeze,
    list_reports,
    list_user_cards,
    request_unfund,
    update_report,
)
from app.services.card_freeze_service import CardFreezeService, card_freeze_service_for
from app.utils.responses import success

router = APIRouter(prefix="/admin", tags=["admin-cards"])

_WRITE_DEPS = [Depends(require_admin), Depends(require_admin_csrf)]


class CardReasonBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=500)


class ReportUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["with_anchor", "resolved", "rejected"]
    resolution_note: str | None = Field(default=None, max_length=500)


def get_admin_card_freezer(db: Session = Depends(get_db)) -> CardFreezeService:
    return card_freeze_service_for(db)


def _rid(request: Request):
    return getattr(request.state, "request_id", None)


def _http(exc: CardAdminError | AdminApprovalError) -> HTTPException:
    detail: dict = {"code": exc.code, "message": exc.message}
    if exc.details:
        detail["details"] = exc.details
    return HTTPException(status_code=exc.status, detail=detail)


def _uuid(raw: str, code: str, message: str) -> UUID:
    try:
        return UUID(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=404, detail={"code": code, "message": message}) from None


def _card_body(db: Session, card_id: UUID, admin: AdminUser, outcome: str) -> dict:
    db.expire_all()
    card = db.get(Card, card_id)
    # ``failed``: held (or still held) on our side, ops alerted, the daily
    # reconcile retries Anchor. Anything else: Anchor matches the card.
    return {
        "card": admin_card_view(db, card, admin),
        "anchor_sync": "failed" if outcome == "failed" else "ok",
    }


@router.get("/users/{user_id}/cards", response_model=None)
async def get_user_cards(
    user_id: str,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("cards.read"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Every card the user had, newest first. Never a card number."""
    uid = _uuid(user_id, "USER_NOT_FOUND", "User not found")
    try:
        cards = list_user_cards(db, uid, admin)
    except CardAdminError as exc:
        raise _http(exc) from exc
    return success({"user_id": str(uid), "cards": cards}, request_id=_rid(request))


@router.post("/cards/{card_id}/compliance-freeze", response_model=None, dependencies=_WRITE_DEPS)
async def freeze_card_for_compliance(
    card_id: str,
    body: CardReasonBody,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("cards.freeze"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
    freezer: Annotated[CardFreezeService, Depends(get_admin_card_freezer)],
):
    """Hold the card now. ``anchor_sync`` is the converge outcome: ``failed``
    means the card is held on our side and ops is alerted; the reconcile retries."""
    cid = _uuid(card_id, "CARD_NOT_FOUND", "Card not found")
    try:
        outcome = await compliance_freeze(
            db, actor=admin, card_id=cid, reason=body.reason, freezer=freezer, request=request
        )
    except CardAdminError as exc:
        raise _http(exc) from exc
    return success(_card_body(db, cid, admin, outcome), request_id=_rid(request))


@router.post("/cards/{card_id}/compliance-unfreeze", response_model=None, dependencies=_WRITE_DEPS)
async def unfreeze_card_for_compliance(
    card_id: str,
    body: CardReasonBody,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("cards.freeze"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
    freezer: Annotated[CardFreezeService, Depends(get_admin_card_freezer)],
):
    """Lift the admin's hold. The card stays held while the user's access
    state stops money out (lift that by reactivating the user)."""
    cid = _uuid(card_id, "CARD_NOT_FOUND", "Card not found")
    try:
        outcome = await compliance_unfreeze(
            db, actor=admin, card_id=cid, reason=body.reason, freezer=freezer, request=request
        )
    except CardAdminError as exc:
        raise _http(exc) from exc
    return success(_card_body(db, cid, admin, outcome), request_id=_rid(request))


@router.post("/cards/{card_id}/unfund", response_model=None, dependencies=_WRITE_DEPS)
async def unfund_held_card(
    card_id: str,
    body: CardReasonBody,
    request: Request,
    response: Response,
    admin: Annotated[AdminUser, Depends(require_permission("funds.hold"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
):
    """Always **202**: a different admin approves the move of a held card's
    money back to the user's balance (``card.unfund``)."""
    cid = _uuid(card_id, "CARD_NOT_FOUND", "Card not found")
    try:
        approval = request_unfund(db, actor=admin, card_id=cid, reason=body.reason, request=request)
    except (CardAdminError, AdminApprovalError) as exc:
        raise _http(exc) from exc
    response.status_code = 202
    return success(
        {
            "approval_required": True,
            "approval": AdminApprovalService.serialize(db, approval, admin),
        },
        request_id=_rid(request),
    )


@router.get("/card-payment-reports", response_model=None)
async def get_card_payment_reports(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("cards.read"))],
    db: Annotated[Session, Depends(get_db)],
    status: str | None = Query(default=None, max_length=12),
    user_id: UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=100_000),
):
    """Reports users sent about card payments, newest first."""
    try:
        page = list_reports(db, status=status, user_id=user_id, limit=limit, offset=offset)
    except CardAdminError as exc:
        raise _http(exc) from exc
    return success(page, request_id=_rid(request))


@router.patch("/card-payment-reports/{report_id}", response_model=None, dependencies=_WRITE_DEPS)
async def patch_card_payment_report(
    report_id: str,
    body: ReportUpdateBody,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("reports.resolve"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Move a report on: ``with_anchor`` (dispute raised with Anchor),
    ``resolved`` or ``rejected`` (both need a resolution note)."""
    rid = _uuid(report_id, "REPORT_NOT_FOUND", "Report not found")
    try:
        view = update_report(
            db,
            actor=admin,
            report_id=rid,
            status=body.status,
            resolution_note=body.resolution_note,
            request=request,
        )
    except CardAdminError as exc:
        raise _http(exc) from exc
    return success(view, request_id=_rid(request))
