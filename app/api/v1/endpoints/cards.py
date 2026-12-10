"""/cards: virtual cards (plan 2026-12-10-virtual-cards, section 4.4).

Every route answers 403 ``FEATURE_DISABLED`` while ``cards_enabled`` is off.
Answers never carry a card number, CVV, expiry or PIN (decision C7): only
``last4`` and the masked number.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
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
from app.db.models.card import Card
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.services import card_settings
from app.services.anchor_money_errors import PaymentsUnavailable
from app.services.card_errors import (
    CardError,
    CardFundingFailed,
    CardsDisabled,
    CardUnfundingFailed,
)
from app.services.card_funding_service import (
    CardFundingService,
    card_funding_service_for,
    transfer_view,
)
from app.services.card_service import (
    CardService,
    card_for_display,
    card_service_for,
    card_view,
    eligibility,
)
from app.services.idempotency_service import IdempotencyConflict, IdempotencyService
from app.services.outbound_limit_service import LimitExceeded
from app.services.p2p_errors import p2p_money_http_error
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


def get_card_funding_service(
    db: Session = Depends(get_db), redis: Redis = Depends(get_redis)
) -> CardFundingService:
    return card_funding_service_for(db, redis)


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


# ── money between the balance and the card (Task C4) ────────────────────────


class CardAmountRequest(BaseModel):
    amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)


# Raised before anything is written: the idempotency slot is released.
_MONEY_ERRORS = (LimitExceeded, WalletSpendLocked, PaymentsUnavailable)


async def _move(
    *,
    direction: str,
    card_id: UUID,
    body: CardAmountRequest,
    request: Request,
    idem_key: str,
    user: User,
    db: Session,
    funding: CardFundingService,
    idem: IdempotencyService,
):
    amount = body.amount.quantize(Decimal("0.01"))
    endpoint = f"/cards/{card_id}/{direction}"
    req_hash = idem.hash_body(user_id=str(user.id), endpoint=endpoint, body={"amount": str(amount)})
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
        ) from None
    if state == "hit":
        assert cached is not None
        return cached[1]
    if state == "in_flight":
        raise await _tx_in_flight(idem, user, idem_key)
    try:
        try:
            if direction == "fund":
                row = await funding.fund(user, card_id, amount)
            else:
                row = await funding.unfund(user, card_id, amount)
        except CardError as exc:
            raise card_http_error(exc) from None
        except _MONEY_ERRORS as exc:
            raise p2p_money_http_error(exc) from None
        if row.status == "failed":
            failed = CardFundingFailed() if direction == "fund" else CardUnfundingFailed()
            raise card_http_error(failed)
        tx = db.get(Transaction, row.transaction_id)
        card_row = db.get(Card, row.card_id)
        out = success(
            {
                "transfer": transfer_view(row, tx),
                "card": card_view(db, card_row, card_settings.load(db)),
            },
            request_id=_rid(request),
        )
        await idem.store(
            user_id=str(user.id),
            key=idem_key,
            request_hash=req_hash,
            response_status=202,
            response_body=out,
        )
        return out
    except HTTPException:
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise


@router.post(
    "/{card_id}/fund",
    response_model=None,
    status_code=202,
    dependencies=[Depends(require_cards_enabled), Depends(require_supported_app)],
)
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def fund_card(
    card_id: UUID,
    body: CardAmountRequest,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    user: User = Depends(require_full_auth_gates),
    _pin_token: str = Depends(require_pin_token),
    db: Session = Depends(get_db),
    funding: CardFundingService = Depends(get_card_funding_service),
    idem: IdempotencyService = Depends(get_idempotency_service),
):
    """Add money from the balance to the card (202: ``completed`` or
    ``pending``). The gate's 428 step up and 423 review answers apply; resend
    the same request with ``X-Step-Up-Token`` and the same Idempotency-Key."""
    return await _move(
        direction="fund",
        card_id=card_id,
        body=body,
        request=request,
        idem_key=idem_key,
        user=user,
        db=db,
        funding=funding,
        idem=idem,
    )


@router.post(
    "/{card_id}/unfund",
    response_model=None,
    status_code=202,
    dependencies=[Depends(require_supported_app)],
)
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def unfund_card(
    card_id: UUID,
    body: CardAmountRequest,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
    funding: CardFundingService = Depends(get_card_funding_service),
    idem: IdempotencyService = Depends(get_idempotency_service),
):
    """Move money from the card back to the balance. No PIN, no limit, no
    gate: the money comes home. Works while the cards flag is off (plan 9:
    emptying a card never stops)."""
    return await _move(
        direction="unfund",
        card_id=card_id,
        body=body,
        request=request,
        idem_key=idem_key,
        user=user,
        db=db,
        funding=funding,
        idem=idem,
    )
