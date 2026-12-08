"""/bills/gift-cards: catalogue, pricing and quote (Sogo)."""

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.api.deps import (
    ensure_service_enabled,
    get_bill_service,
    get_gift_card_service,
    get_idempotency_service,
    require_full_auth_gates,
    require_idempotency_key,
    require_pin_token,
    require_service_enabled,
    require_supported_app,
)
from app.api.v1.endpoints.bills import (
    ANCHOR_PURCHASE_ERRORS,
    _track_reference,
    _tx_in_flight,
    anchor_purchase_http_error,
)
from app.core.limiter import limiter, per_user_or_ip
from app.core.logger import log
from app.db.models.user import User
from app.integrations.sogo.errors import SogoNotFound, SogoPermanentError, SogoTemporaryError
from app.schemas.gift_cards import (
    GiftCardCountryView,
    GiftCardProductView,
    GiftCardPurchaseRequest,
    GiftCardPurchaseResponse,
    GiftCardQuoteRequest,
    GiftCardQuoteResponse,
)
from app.services.bill_service import BillService, PriceChanged
from app.services.gift_card_service import (
    GiftCardLimitExceeded,
    GiftCardLockUnavailable,
    GiftCardProductNotFound,
    GiftCardPurchaseInProgress,
    GiftCardService,
    InvalidGiftCardAmount,
)
from app.services.idempotency_service import IdempotencyConflict, IdempotencyService
from app.services.wallet_service import InsufficientBalance, WalletSpendLocked
from app.utils.responses import success

router = APIRouter(prefix="/bills/gift-cards", tags=["gift-cards"])


def _unavailable(exc: Exception) -> HTTPException:
    log.warning("gift card catalogue provider failure: %s", type(exc).__name__)
    return HTTPException(
        status_code=503,
        detail={
            "code": "GIFT_CARD_PROVIDER_UNAVAILABLE",
            "message": "Gift cards are temporarily unavailable. Try again shortly.",
        },
    )


def _rid(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


@router.get("/countries", response_model=None)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def list_gift_card_countries(
    request: Request,
    user: User = Depends(require_service_enabled("gift_card")),
    svc: GiftCardService = Depends(get_gift_card_service),
):
    try:
        countries = await svc.list_countries()
    except (SogoTemporaryError, SogoPermanentError) as exc:
        raise _unavailable(exc)
    data = {
        "countries": [
            GiftCardCountryView(**c.model_dump()).model_dump(mode="json") for c in countries
        ]
    }
    return success(data, request_id=_rid(request))


@router.get("/products", response_model=None)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def list_gift_card_products(
    request: Request,
    country_code: str = Query(min_length=2, max_length=2),
    search: str | None = Query(default=None, max_length=50),
    user: User = Depends(require_service_enabled("gift_card")),
    svc: GiftCardService = Depends(get_gift_card_service),
):
    try:
        products = await svc.list_products(country_code, search)
    except (SogoTemporaryError, SogoPermanentError) as exc:
        raise _unavailable(exc)
    data = {
        "products": [
            GiftCardProductView(**p.model_dump()).model_dump(mode="json") for p in products
        ]
    }
    return success(data, request_id=_rid(request))


@router.post("/quote", response_model=None, status_code=200)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def quote_gift_card(
    request: Request,
    body: GiftCardQuoteRequest,
    user: User = Depends(require_service_enabled("gift_card")),
    svc: GiftCardService = Depends(get_gift_card_service),
):
    try:
        product = await svc.get_product(body.product_id, body.country_code)
        price = await svc.quote(
            body.product_id, body.country_code, body.amount, body.quantity, live=False
        )
    except GiftCardProductNotFound as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "UNKNOWN_GIFT_CARD_PRODUCT", "message": str(exc)},
        )
    except InvalidGiftCardAmount as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_GIFT_CARD_AMOUNT", "message": str(exc)},
        )
    except SogoNotFound:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "UNKNOWN_GIFT_CARD_PRODUCT",
                "message": "This gift card is not available.",
            },
        )
    except (SogoTemporaryError, SogoPermanentError) as exc:
        raise _unavailable(exc)
    out = GiftCardQuoteResponse(
        unit_price_ngn=price.unit_price_ngn,
        cost_ngn=price.cost_ngn,
        fee=price.fee,
        total=price.total,
        quantity=body.quantity,
        amount=body.amount,
        currency=product.currency,
    )
    return success(out.model_dump(mode="json"), request_id=_rid(request))


@router.post("", response_model=None, status_code=200, dependencies=[Depends(require_supported_app)])
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def purchase_gift_card(
    request: Request,
    body: GiftCardPurchaseRequest,
    idem_key: str = Depends(require_idempotency_key),
    user: User = Depends(require_full_auth_gates),
    _pin_token: str = Depends(require_pin_token),
    bill_svc: BillService = Depends(get_bill_service),
    idem: IdempotencyService = Depends(get_idempotency_service),
):
    """Buy gift cards from the wallet. The response never carries codes (it is
    cached for idempotent replay); they arrive on GET /transactions/{ref}."""
    ensure_service_enabled("gift_card")

    req_hash = idem.hash_body(
        user_id=str(user.id),
        endpoint="/bills/gift-cards",
        body=body.model_dump(mode="json"),
    )
    try:
        state, cached = await idem.lookup_or_acquire(
            user_id=str(user.id),
            key=idem_key,
            request_hash=req_hash,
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
    _track_reference(bill_svc, idem, user, idem_key)

    try:
        try:
            result = await bill_svc.purchase_gift_card(
                user=user,
                product_id=body.product_id,
                country_code=body.country_code,
                amount=body.amount,
                quantity=body.quantity,
                expected_amount=body.expected_amount,
            )
        except GiftCardPurchaseInProgress:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "GIFT_CARD_PURCHASE_IN_PROGRESS",
                    "message": "Another gift card purchase is in progress. Try again in a moment.",
                },
            )
        except GiftCardLockUnavailable as exc:
            raise _unavailable(exc)
        except GiftCardProductNotFound as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "UNKNOWN_GIFT_CARD_PRODUCT", "message": str(exc)},
            )
        except SogoNotFound:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "UNKNOWN_GIFT_CARD_PRODUCT",
                    "message": "This gift card is not available.",
                },
            )
        except InvalidGiftCardAmount as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": "INVALID_GIFT_CARD_AMOUNT", "message": str(exc)},
            )
        except GiftCardLimitExceeded as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "GIFT_CARD_LIMIT",
                    "message": "This purchase is above your gift card limit.",
                    "details": {"reason": exc.reason},
                },
            )
        except PriceChanged as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "PRICE_CHANGED",
                    "message": "The price has changed. Please review the new price.",
                    "details": {"current_amount": str(exc.current_amount)},
                },
            )
        except (SogoTemporaryError, SogoPermanentError) as exc:
            # Only the pre-purchase catalogue / price lookup raises these; no tx exists.
            raise _unavailable(exc)
        except WalletSpendLocked:
            raise HTTPException(
                status_code=423,
                detail={
                    "code": "WALLET_SPEND_LOCKED",
                    "message": (
                        "Your wallet is on hold because a recent transfer put "
                        "your balance above your KYC limit. Upgrade your KYC to "
                        "spend from your wallet."
                    ),
                },
            )
        except InsufficientBalance:
            raise HTTPException(
                status_code=402,
                detail={
                    "code": "INSUFFICIENT_BALANCE",
                    "message": "Wallet balance is not enough for this purchase",
                },
            )

        tx = result.tx
        meta = tx.meta or {}
        body_out = success(
            GiftCardPurchaseResponse(
                reference=tx.reference,
                status=tx.status.value,
                amount=tx.amount,
                quantity=int(meta.get("quantity", body.quantity)),
            ).model_dump(mode="json"),
            request_id=_rid(request),
        )
        await idem.store(
            user_id=str(user.id),
            key=idem_key,
            request_hash=req_hash,
            response_status=200,
            response_body=body_out,
        )
        return body_out
    except ANCHOR_PURCHASE_ERRORS as exc:
        raise await anchor_purchase_http_error(exc, idem, user, idem_key)
    except HTTPException:
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise
    except Exception:
        # Unexpected failure: a debit may already be held, so keep the
        # in-flight key (same-key retry gets 409 TX_IN_FLIGHT, never a 2nd tx).
        raise
