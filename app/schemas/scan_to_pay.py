from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.services.scan_code import MAX_CODE_CHARS

Kind = Literal["personal", "business", "request"]
MerchantKind = Literal["merchant", "request"]


class ScanCodeOut(BaseModel):
    """My code and business code."""

    kind: Kind
    code: str
    qr_text: str
    name: str
    business_name: str | None


class ScanRequestOut(BaseModel):
    id: str
    kind: Kind
    code: str
    qr_text: str
    name: str
    business_name: str | None
    # True for a merchant request: paid into the verified business account.
    merchant: bool = False
    amount: Decimal
    status: Literal["pending", "paying", "paid", "cancelled", "expired"]
    expires_at: datetime
    paid_at: datetime | None
    payer_name: str | None


class ScanRequestCodeIn(BaseModel):
    # Naira, at most 2 decimals, greater than zero. Never a float.
    amount: Decimal = Field(gt=0, max_digits=15, decimal_places=2)
    business: bool = False
    # Business plan 4.6: a request paid into the caller's verified business.
    merchant: bool = False

    @field_validator("amount", mode="before")
    @classmethod
    def _no_floats(cls, v):
        if isinstance(v, float):
            raise ValueError("amount must be a string")
        return v


class ScanResolveIn(BaseModel):
    # The bare code or the full QR text, bounded before any decoding.
    code: str = Field(min_length=1, max_length=MAX_CODE_CHARS + 512)


class ScanResolveOut(BaseModel):
    recipient_ref: str
    name: str
    business_name: str | None
    kind: Kind
    amount: Decimal | None
    code_expires_at: datetime | None
    request_id: str | None
    expires_in: int


class MerchantResolveOut(BaseModel):
    """A merchant code or merchant request (business plan 4.6, B15): the
    registered name and the verified mark; there is no ``name`` field."""

    recipient_ref: str
    business_name: str
    verified_business: Literal[True]
    kind: MerchantKind
    amount: Decimal | None
    code_expires_at: datetime | None
    request_id: str | None
    expires_in: int


def resolve_out(**data):
    """The resolve body for either payee kind."""
    if data.get("verified_business"):
        return MerchantResolveOut(**data)
    return ScanResolveOut(**data)


class MerchantCodeOut(BaseModel):
    kind: Literal["merchant"]
    code: str
    qr_text: str
    business_id: str
    business_name: str
    verified_business: Literal[True]


class BusinessIn(BaseModel):
    # Length and characters are checked after cleaning, as BUSINESS_NAME_INVALID.
    name: str = Field(max_length=200)


class BusinessOut(BaseModel):
    enabled: bool
    eligible: bool
    business_name: str | None
