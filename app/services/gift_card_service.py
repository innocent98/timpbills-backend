"""Gift card catalogue, pricing and quotes (Sogo)."""

import json
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.integrations.sogo.schemas import SogoCountry, SogoProduct

_CENT = Decimal("0.01")
COUNTRIES_KEY = "sogo:countries"
CATALOGUE_TTL = 600
QUOTE_TTL = 60


class GiftCardProductNotFound(Exception):
    """Product absent from Sogo's catalogue or not on the allow list."""


class InvalidGiftCardAmount(Exception):
    """Face amount not offered by the product."""


@dataclass(frozen=True)
class GiftCardPrice:
    unit_price_ngn: Decimal
    cost_ngn: Decimal
    fee: Decimal
    total: Decimal


def _q(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def price_gift_card(
    unit_price_ngn: Decimal, quantity: int, markup_percent: Decimal
) -> GiftCardPrice:
    """Pure pricing: the markup fee rounds up to the kobo."""
    unit = _q(unit_price_ngn)
    cost = _q(unit * quantity)
    fee = (cost * markup_percent / Decimal("100")).quantize(_CENT, rounding=ROUND_CEILING)
    return GiftCardPrice(unit_price_ngn=unit, cost_ngn=cost, fee=fee, total=cost + fee)


class GiftCardService:
    def __init__(self, db: Session, redis: Redis, sogo) -> None:
        self._db = db
        self._redis = redis
        self._sogo = sogo

    async def _cache_get(self, key: str) -> str | None:
        try:
            return await self._redis.get(key)
        except RedisError as exc:
            log.warning("gift_card cache read failed: %s", exc)
            return None

    async def _cache_set(self, key: str, value: str, ttl: int) -> None:
        try:
            await self._redis.set(key, value, ex=ttl)
        except RedisError as exc:
            log.warning("gift_card cache write failed: %s", exc)

    async def list_countries(self) -> list[SogoCountry]:
        cached = await self._cache_get(COUNTRIES_KEY)
        if cached is not None:
            countries = [SogoCountry.model_validate(c) for c in json.loads(cached)]
        else:
            countries = await self._sogo.list_countries()
            if countries:
                await self._cache_set(
                    COUNTRIES_KEY,
                    json.dumps([c.model_dump(mode="json") for c in countries]),
                    CATALOGUE_TTL,
                )
        allowed = settings.gift_card_allowed_countries()
        if allowed:
            countries = [c for c in countries if c.code.upper() in allowed]
        return countries

    async def _catalogue(self, country_code: str) -> list[SogoProduct]:
        key = f"sogo:products:{country_code}"
        cached = await self._cache_get(key)
        if cached is not None:
            return [SogoProduct.model_validate(p) for p in json.loads(cached)]
        products = await self._sogo.list_products(country_code=country_code)
        if products:
            await self._cache_set(
                key, json.dumps([p.model_dump(mode="json") for p in products]), CATALOGUE_TTL
            )
        return list(products)

    async def list_products(
        self, country_code: str, search: str | None = None
    ) -> list[SogoProduct]:
        country = country_code.upper()
        allowed_countries = settings.gift_card_allowed_countries()
        if allowed_countries and country not in allowed_countries:
            return []
        products = await self._catalogue(country)
        allowed_ids = settings.gift_card_allowed_product_ids()
        if allowed_ids:
            products = [p for p in products if p.id in allowed_ids]
        if search:
            q = search.strip().lower()
            products = [p for p in products if q in p.name.lower() or q in p.brand.lower()]
        return products

    async def get_product(self, product_id: int, country_code: str) -> SogoProduct:
        for p in await self.list_products(country_code):
            if p.id == product_id:
                return p
        raise GiftCardProductNotFound(f"unknown gift card product {product_id}")

    @staticmethod
    def validate_amount(product: SogoProduct, amount: Decimal) -> None:
        if product.denomination_type == "fixed":
            if amount not in product.fixed_amounts:
                raise InvalidGiftCardAmount("This amount is not available for this gift card.")
            return
        lo, hi = product.min_amount, product.max_amount
        if amount <= 0 or (lo is not None and amount < lo) or (hi is not None and amount > hi):
            raise InvalidGiftCardAmount("This amount is outside the range for this gift card.")

    async def quote(
        self,
        product_id: int,
        country_code: str,
        amount: Decimal,
        quantity: int,
        *,
        live: bool,
    ) -> GiftCardPrice:
        """Price a purchase. ``live=True`` bypasses the 60 s quote cache (used
        by the buy path); the fresh value is still written back."""
        product = await self.get_product(product_id, country_code)
        self.validate_amount(product, amount)
        key = f"sogo:calc:{product_id}:{amount.normalize():f}:{quantity}"
        unit: Decimal | None = None
        if not live:
            cached = await self._cache_get(key)
            if cached is not None:
                unit = Decimal(cached)
        if unit is None:
            q = await self._sogo.calculate(product_id=product_id, amount=amount, quantity=quantity)
            unit = q.unit_price_ngn
            await self._cache_set(key, str(unit), QUOTE_TTL)
        return price_gift_card(unit, quantity, settings.GIFT_CARD_MARKUP_PERCENT)
