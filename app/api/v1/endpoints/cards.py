"""/cards: virtual cards (plan 2026-12-10-virtual-cards, section 4.4).

While ``cards_enabled`` is off, creating a card and adding money answer 403
``FEATURE_DISABLED``. Reading cards, moving money back, freezing, unfreezing
and closing stay open, so a user who already holds a card can always see it,
stop it and empty it (plan section 9).
Answers never carry a card number, CVV, expiry or PIN (decision C7): only
``last4`` and the masked number.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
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
from app.core.security import decode_token
from app.db.models.card import Card
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.services import card_settings
from app.services.anchor_money_errors import PaymentsUnavailable
from app.services.card_admin_service import REPORT_SENT_MESSAGE, file_report, report_view
from app.services.card_errors import (
    CardBadCursor,
    CardError,
    CardFundingFailed,
    CardsDisabled,
    CardUnfundingFailed,
)
from app.services.card_freeze_service import CardFreezeService, card_freeze_service_for
from app.services.card_funding_service import (
    CardFundingService,
    card_funding_service_for,
    transfer_view,
)
from app.services.card_payment_service import (
    PAGE_MAX,
    BadCursor,
    list_payments,
    payment_view,
)
from app.services.card_reveal_service import CardRevealService, card_reveal_service_for
from app.services.card_service import (
    CardService,
    card_for_display,
    card_service_for,
    card_view,
    eligibility,
    live_card,
)
from app.services.card_terminate_service import (
    CardTerminateService,
    card_terminate_service_for,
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


def get_card_freeze_service(db: Session = Depends(get_db)) -> CardFreezeService:
    return card_freeze_service_for(db)


def get_card_terminate_service(
    db: Session = Depends(get_db), redis: Redis = Depends(get_redis)
) -> CardTerminateService:
    return card_terminate_service_for(db, redis)


def get_card_reveal_service(
    db: Session = Depends(get_db), redis: Redis = Depends(get_redis)
) -> CardRevealService:
    return card_reveal_service_for(db, redis)


def _rid(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


@router.get("", response_model=None)
async def get_cards(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    """The Cards tab: eligibility, the fee and limit for the empty state, and
    the card (live, or the latest one that failed) when there is one.

    With the flag off it stays open: ``enabled`` is false, nobody is
    eligible (reason ``cards_disabled``), and only a live card is shown, so a
    holder can still see and empty it. No card means ``card`` is null."""
    cfg = card_settings.load(db)
    enabled = card_settings.cards_enabled(db)
    elig = eligibility(db, user, cfg)
    reasons = list(elig.reasons) if enabled else ["cards_disabled", *elig.reasons]
    card = card_for_display(db, user.id) if enabled else live_card(db, user.id)
    return success(
        {
            "enabled": enabled,
            "eligible": enabled and elig.eligible,
            "reasons": reasons,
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


@router.get("/{card_id}", response_model=None)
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


@router.get("/{card_id}/payments", response_model=None)
async def get_card_payments(
    card_id: UUID,
    request: Request,
    cursor: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=20, ge=1, le=PAGE_MAX),
    user: User = Depends(require_full_auth_gates),
    service: CardService = Depends(get_card_service),
    db: Session = Depends(get_db),
):
    """The card's payments, newest first (Task C5). Open while the flag is
    off, like the card itself: a holder can always see what was spent."""
    try:
        card = service.get_own(user.id, card_id)
        rows, next_cursor = list_payments(db, card.id, cursor=cursor, limit=limit)
    except CardError as exc:
        raise card_http_error(exc)
    except BadCursor:
        raise card_http_error(CardBadCursor())
    return success(
        {"payments": [payment_view(p) for p in rows], "next_cursor": next_cursor},
        request_id=_rid(request),
    )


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


# ── freeze, unfreeze and close (Task C6) ────────────────────────────────────


@router.post("/{card_id}/freeze", response_model=None, dependencies=[Depends(require_supported_app)])
@limiter.limit("20/minute", key_func=per_user_or_ip)
async def freeze_card(
    card_id: UUID,
    request: Request,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
    freezes: CardFreezeService = Depends(get_card_freeze_service),
):
    """Freeze the card (no PIN: stopping a card must be one tap). Idempotent.
    A card frozen for compliance answers 423 ``CARD_UNAVAILABLE``."""
    try:
        card = await freezes.freeze(user, card_id)
    except CardError as exc:
        raise card_http_error(exc) from None
    return success(card_view(db, card, card_settings.load(db)), request_id=_rid(request))


@router.post(
    "/{card_id}/unfreeze", response_model=None, dependencies=[Depends(require_supported_app)]
)
@limiter.limit("20/minute", key_func=per_user_or_ip)
async def unfreeze_card(
    card_id: UUID,
    request: Request,
    user: User = Depends(require_full_auth_gates),
    _pin_token: str = Depends(require_pin_token),
    db: Session = Depends(get_db),
    freezes: CardFreezeService = Depends(get_card_freeze_service),
):
    """Unfreeze a card the user froze (PIN token: it lets money move again).
    Never lifts a compliance freeze (423 ``CARD_UNAVAILABLE``); Anchor keeping
    it frozen answers 409 ``UNFREEZE_REFUSED``."""
    try:
        card = await freezes.unfreeze(user, card_id)
    except CardError as exc:
        raise card_http_error(exc) from None
    return success(card_view(db, card, card_settings.load(db)), request_id=_rid(request))


@router.delete(
    "/{card_id}",
    response_model=None,
    status_code=202,
    dependencies=[Depends(require_supported_app)],
)
@limiter.limit("5/minute", key_func=per_user_or_ip)
async def close_card(
    card_id: UUID,
    request: Request,
    user: User = Depends(require_full_auth_gates),
    _pin_token: str = Depends(require_pin_token),
    db: Session = Depends(get_db),
    closer: CardTerminateService = Depends(get_card_terminate_service),
):
    """Close the card (202, status ``closing``): money on it comes back to the
    balance, then the card is cancelled at Anchor. Idempotent while closing."""
    try:
        card = closer.request_close(user, card_id)
    except CardError as exc:
        raise card_http_error(exc) from None
    return success(card_view(db, card, card_settings.load(db)), request_id=_rid(request))


# ── showing the card details (Task C7) ──────────────────────────────────────

# The answer holds a reveal token: no cache anywhere, ever.
_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


@router.post(
    "/{card_id}/reveal",
    response_model=None,
    dependencies=[Depends(require_cards_enabled), Depends(require_supported_app)],
)
@limiter.limit("10/hour", key_func=per_user_or_ip)
async def reveal_card(
    card_id: UUID,
    request: Request,
    user: User = Depends(require_full_auth_gates),
    pin_token: str = Depends(require_pin_token),
    revealer: CardRevealService = Depends(get_card_reveal_service),
):
    """A short lived pass to fetch the card number, expiry, CVV and PIN straight
    from Anchor (decision C7): ``{reveal_token, expires_at, expires_in_seconds,
    details_url}``. The app calls ``GET details_url`` with ``Authorization:
    Bearer <reveal_token>``; our servers never see the details.

    Needs a PIN token minted in the last 60 seconds (PIN entry or biometric
    approval), used once for this; 5 a user an hour. ``Cache-Control: no-store``."""
    try:
        out = await revealer.reveal(user, card_id, decode_token(pin_token))
    except CardError as exc:
        raise card_http_error(exc) from None
    return JSONResponse(content=success(out, request_id=_rid(request)), headers=_NO_STORE)


# ── "Report a problem" with a payment (Task C8) ─────────────────────────────


class ReportBody(BaseModel):
    reason: Literal["not_recognised", "not_received", "wrong_amount", "charged_twice", "other"]
    note: str | None = Field(default=None, max_length=500)


@router.post(
    "/{card_id}/payments/{payment_id}/report",
    response_model=None,
    status_code=201,
    dependencies=[Depends(require_supported_app)],
)
@limiter.limit("10/hour", key_func=per_user_or_ip)
async def report_card_payment(
    card_id: UUID,
    payment_id: UUID,
    body: ReportBody,
    request: Request,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
    freezes: CardFreezeService = Depends(get_card_freeze_service),
):
    """**201** with ``{report, card, message}``. ``not_recognised`` also
    freezes the card (a user freeze the user can lift). One open report per
    payment (409 ``CARD_REPORT_EXISTS``). Open while the flag is off."""
    try:
        report, _frozen = await file_report(
            db, user=user, card_id=card_id, payment_id=payment_id, reason=body.reason,
            note=body.note, freezer=freezes,
        )
    except CardError as exc:
        raise card_http_error(exc) from None
    db.expire_all()
    card = db.get(Card, card_id)
    return success(
        {
            "report": report_view(report),
            "card": card_view(db, card, card_settings.load(db)),
            "message": REPORT_SENT_MESSAGE,
        },
        request_id=_rid(request),
    )
