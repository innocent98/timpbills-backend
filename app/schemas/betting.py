from decimal import Decimal

from pydantic import BaseModel, Field, field_validator


def _whole_naira(v: Decimal) -> Decimal:
    if v != v.to_integral_value():
        raise ValueError("amount must be a whole number of naira")
    return v


class BettingProviderView(BaseModel):
    slug: str
    name: str
    init: str
    # Our own hosted logo for this operator, or null (the app shows initials).
    logo_url: str | None = None


class BettingVerifyRequest(BaseModel):
    provider: str = Field(min_length=2, max_length=30)
    account_id: str = Field(min_length=1, max_length=40)


class BettingVerifyResponse(BaseModel):
    provider: str
    account_id: str
    account_name: str
    min_amount: str | None = None


class BettingPurchaseRequest(BaseModel):
    provider: str = Field(min_length=2, max_length=30)
    account_id: str = Field(min_length=1, max_length=40)
    amount: Decimal = Field(gt=Decimal("0"), le=Decimal("10000000"))
    expected_amount: Decimal = Field(gt=Decimal("0"), le=Decimal("10000000"))

    @field_validator("amount")
    @classmethod
    def _whole(cls, v: Decimal) -> Decimal:
        return _whole_naira(v)

    @field_validator("provider")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.strip().lower()


class BettingPurchaseResponse(BaseModel):
    reference: str
    status: str
    amount: Decimal
    fee: Decimal
    provider_name: str
    account_id_masked: str
    account_name: str

    @field_validator("amount", "fee")
    @classmethod
    def _two_places(cls, v: Decimal) -> Decimal:
        return v.quantize(Decimal("0.01"))


class BettingRecentView(BaseModel):
    provider: str
    provider_name: str
    account_id: str
    account_name: str
