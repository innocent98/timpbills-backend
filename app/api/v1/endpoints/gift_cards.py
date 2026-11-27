"""/bills/gift-cards: catalogue, pricing and quote (Sogo)."""

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.api.deps import get_gift_card_service, require_service_enabled
from app.core.limiter import limiter, per_user_or_ip
from app.core.logger import log
from app.db.models.user import User
from app.integrations.sogo.errors import SogoNotFound, SogoPermanentError, SogoTemporaryError
from app.schemas.gift_cards import (
    GiftCardCountryView,
    GiftCardProductView,
    GiftCardQuoteRequest,
    GiftCardQuoteResponse,
)
from app.services.gift_card_service import (
    GiftCardProductNotFound,
    GiftCardService,
    InvalidGiftCardAmount,
)
from app.utils.responses import success

router = APIRouter(prefix="/bills/gift-cards", tags=["gift-cards"])


def _unavailable(exc: Exception) -> HTTPException:
    log.warning("gift card catalogue provider failure: %s", type(exc).__name__)
    return HTTPException(
        status_code=503,
        detail={
            "code": "SERVICE_UNAVAILABLE",
            "message": "Gift cards are temporarily unavailable. Please try again shortly.",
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
