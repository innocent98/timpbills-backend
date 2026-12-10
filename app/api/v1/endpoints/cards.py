"""/cards: virtual cards (plan 2026-12-10-virtual-cards, section 4.4).

Every route answers 403 ``FEATURE_DISABLED`` while ``cards_enabled`` is off.
Answers never carry a card number, CVV, expiry or PIN (decision C7): only
``last4`` and the masked number.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from redis.asyncio import Redis
from sqlalchemy.orm import Session

from app.api.deps import (
    get_db,
    get_idempotency_service,
    get_redis,
    require_full_auth_gates,
    require_idempotency_key,
    require_pin_token,
    require_supported_app,
)
from app.api.v1.endpoints.bills import (
    ANCHOR_PURCHASE_ERRORS,
    _tx_in_flight,
    anchor_purchase_http_error,
    spend_locked_http_error,
)
from app.core.limiter import limiter, per_user_or_ip
from app.db.models.user import User
from app.services import card_settings
from app.services.card_errors import CardError, CardsDisabled
from app.services.card_service import (
    CardService,
    card_for_display,
    card_service_for,
    card_view,
    eligibility,
)
from app.services.idempotency_service import IdempotencyConflict, IdempotencyService
from app.services.wallet_service import WalletSpendLocked
from app.utils.responses import success

router = APIRouter(prefix="/cards", tags=["cards"])


def card_http_error(exc: CardError) -> HTTPException:
    detail: dict = {"code": exc.code, "message": exc.message}
    if exc.details:
        detail["details"] = exc.details
    return HTTPException(status_code=exc.status, detail=detail)


def require_cards_enabled(db: Session = Depends(get_db)) -> None:
    if not card_settings.cards_enabled(db):
        raise card_http_error(CardsDisabled())


def get_card_service(
    db: Session = Depends(get_db), redis: Redis = Depends(get_redis)
) -> CardService:
    return card_service_for(db, redis)


def _rid(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


@router.get("", response_model=None, dependencies=[Depends(require_cards_enabled)])
async def get_cards(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    """The Cards tab: eligibility, the fee and limit for the empty state, and
    the card (live, or the latest one that failed) when there is one."""
    cfg = card_settings.load(db)
    elig = eligibility(db, user, cfg)
    card = card_for_display(db, user.id)
    return success(
        {
            "eligible": elig.eligible,
            "reasons": elig.reasons,
            "fee": str(cfg.creation_fee),
            "monthly_limit": str(cfg.monthly_funding_limit),
            "min_funding": str(cfg.min_funding),
            "card": card_view(db, card, cfg) if card is not None else None,
        },
        request_id=_rid(request),
    )


@router.post(
    "",
    response_model=None,
    status_code=202,
    dependencies=[Depends(require_cards_enabled), Depends(require_supported_app)],
)
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def create_card(
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    user: User = Depends(require_full_auth_gates),
    _pin_token: str = Depends(require_pin_token),
    db: Session = Depends(get_db),
    service: CardService = Depends(get_card_service),
    idem: IdempotencyService = Depends(get_idempotency_service),
):
    """Create the user's card and take the fee (202: the card may still be
    ``creating``; poll ``GET /cards/{id}``)."""
    req_hash = idem.hash_body(user_id=str(user.id), endpoint="/cards", body={})
    try:
        state, cached = await idem.lookup_or_acquire(
            user_id=str(user.id), key=idem_key, request_hash=req_hash
        )
    except IdempotencyConflict:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "IDEMPOTENCY_CONFLICT",
                "message": "Idempotency key reused with different request",
            },
        )
    if state == "hit":
        assert cached is not None
        return cached[1]
    if state == "in_flight":
        raise await _tx_in_flight(idem, user, idem_key)

    try:
        try:
            card = await service.create(user)
        except CardError as exc:
            raise card_http_error(exc)
        except WalletSpendLocked as exc:
            raise spend_locked_http_error(exc)
        body = success(card_view(db, card, card_settings.load(db)), request_id=_rid(request))
        await idem.store(
            user_id=str(user.id),
            key=idem_key,
            request_hash=req_hash,
            response_status=202,
            response_body=body,
        )
        return body
    except ANCHOR_PURCHASE_ERRORS as exc:
        raise await anchor_purchase_http_error(exc, idem, user, idem_key)
    except HTTPException:
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise


@router.get("/{card_id}", response_model=None, dependencies=[Depends(require_cards_enabled)])
async def get_card(
    card_id: UUID,
    request: Request,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
    service: CardService = Depends(get_card_service),
):
    try:
        card = service.get_own(user.id, card_id)
    except CardError as exc:
        raise card_http_error(exc)
    return success(card_view(db, card, card_settings.load(db)), request_id=_rid(request))
