from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.core.config import settings


class GiftCardCountryView(BaseModel):
    code: str
    name: str
    flag_url: str | None = None


class GiftCardProductView(BaseModel):
    id: int
    name: str
    brand: str
    country_code: str
    currency: str
    logo_url: str | None = None
    denomination_type: Literal["fixed", "range"]
    fixed_amounts: list[Decimal] = []
    min_amount: Decimal | None = None
    max_amount: Decimal | None = None
    redeem_instructions: str | None = None

    @field_validator("fixed_amounts", "min_amount", "max_amount")
    @classmethod
    def _two_places(cls, v):
        if v is None:
            return v
        if isinstance(v, list):
            return [x.quantize(Decimal("0.01")) for x in v]
        return v.quantize(Decimal("0.01"))


class GiftCardQuoteRequest(BaseModel):
    product_id: int
    country_code: str = Field(min_length=2, max_length=2)
    amount: Decimal = Field(gt=Decimal("0"))
    quantity: int = Field(ge=1)

    @field_validator("quantity")
    @classmethod
    def _max_quantity(cls, v: int) -> int:
        if v > settings.GIFT_CARD_MAX_QUANTITY:
            raise ValueError(f"quantity must be at most {settings.GIFT_CARD_MAX_QUANTITY}")
        return v


class GiftCardQuoteResponse(BaseModel):
    unit_price_ngn: Decimal
    cost_ngn: Decimal
    fee: Decimal
    total: Decimal
    quantity: int
    amount: Decimal
    currency: str

    @field_validator("unit_price_ngn", "cost_ngn", "fee", "total", "amount")
    @classmethod
    def _two_places(cls, v: Decimal) -> Decimal:
        return v.quantize(Decimal("0.01"))


class GiftCardPurchaseRequest(BaseModel):
    product_id: int
    country_code: str = Field(min_length=2, max_length=2)
    amount: Decimal = Field(gt=Decimal("0"))
    quantity: int = Field(ge=1)
    expected_amount: Decimal = Field(gt=Decimal("0"))

    @field_validator("country_code")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.upper()

    @field_validator("quantity")
    @classmethod
    def _max_quantity(cls, v: int) -> int:
        if v > settings.GIFT_CARD_MAX_QUANTITY:
            raise ValueError(f"quantity must be at most {settings.GIFT_CARD_MAX_QUANTITY}")
        return v


class GiftCardPurchaseResponse(BaseModel):
    reference: str
    status: str
    amount: Decimal
    quantity: int

    @field_validator("amount")
    @classmethod
    def _two_places(cls, v: Decimal) -> Decimal:
        return v.quantize(Decimal("0.01"))
