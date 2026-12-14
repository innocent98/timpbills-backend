"""Schemas of the bank transfer lookup endpoints (phase 6)."""

import re
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.services.spend_categories import TransferCategory

_ACCOUNT_NUMBER = re.compile(r"[0-9]{10}")
_BANK_CODE = re.compile(r"[A-Za-z0-9]{1,10}")  # anchor_counterparties.bank_code is String(10)


class BankOut(BaseModel):
    code: str
    name: str
    # Our own hosted logo for this NIP code, or null (the app shows initials).
    logo_url: str | None = None


class BankResolveRequest(BaseModel):
    bank_code: str
    account_number: str

    @field_validator("bank_code")
    @classmethod
    def _bank_code(cls, v: str) -> str:
        v = v.strip()
        if not _BANK_CODE.fullmatch(v):
            raise ValueError("invalid bank code")
        return v

    @field_validator("account_number")
    @classmethod
    def _account_number(cls, v: str) -> str:
        v = v.strip()
        if not _ACCOUNT_NUMBER.fullmatch(v):  # ASCII digits only, never \d
            raise ValueError("account number must be 10 digits")
        return v


class BankSuggestRequest(BaseModel):
    account_number: str

    @field_validator("account_number")
    @classmethod
    def _account_number(cls, v: str) -> str:
        v = v.strip()
        if not _ACCOUNT_NUMBER.fullmatch(v):  # ASCII digits only, never \d
            raise ValueError("account number must be 10 digits")
        return v


class BankSuggestion(BaseModel):
    """One bank that answered for the number. ``bank`` rows carry
    ``account_name`` and ``beneficiary_ref``; a ``timpbills`` row carries
    ``name`` and ``recipient_ref``, as resolve does."""

    route: Literal["bank", "timpbills"]
    bank_code: str
    bank_name: str
    logo_url: str | None = None
    account_name: str | None = None
    beneficiary_ref: str | None = None
    name: str | None = None
    recipient_ref: str | None = None
    expires_in: int


class BankSuggestResponse(BaseModel):
    # False while the feature is switched off: the app shows nothing.
    enabled: bool
    suggestions: list[BankSuggestion]


class BankRouteResponse(BaseModel):
    route: Literal["bank"]
    beneficiary_ref: str
    account_name: str
    bank_name: str
    logo_url: str | None = None
    expires_in: int


class TimpbillsRouteResponse(BaseModel):
    route: Literal["timpbills"]
    recipient_ref: str
    name: str
    expires_in: int


def _no_floats(v):
    if isinstance(v, float):
        raise ValueError("amount must be a string")
    return v


class BankPreviewRequest(BaseModel):
    beneficiary_ref: str = Field(min_length=1, max_length=2000)
    # Naira, at most 2 decimals, greater than zero. Never a float.
    amount: Decimal = Field(gt=0, max_digits=15, decimal_places=2)

    _amount_not_float = field_validator("amount", mode="before")(_no_floats)


class BankPreviewResponse(BaseModel):
    amount: str
    fee: str
    stamp_duty: str
    total: str
    free_transfers_left_today: int
    daily_remaining: str


class BankSendRequest(BaseModel):
    beneficiary_ref: str = Field(min_length=1, max_length=2000)
    amount: Decimal = Field(gt=0, max_digits=15, decimal_places=2)
    # The fee the user saw in the preview; a different fee is 409 FEE_CHANGED.
    expected_fee: Decimal = Field(ge=0, max_digits=15, decimal_places=2)
    # No raw cap here: a schema error would echo the text. The 100 character
    # rule is enforced after cleaning, as NARRATION_TOO_LONG.
    narration: str | None = None
    # What the money is for; kept on the transaction, never part of the idempotency hash.
    category: TransferCategory | None = None

    _amount_not_float = field_validator("amount", "expected_fee", mode="before")(_no_floats)


class BankSendResponse(BaseModel):
    reference: str
    # processing (accepted, settling), pending (outcome unknown), or the
    # current state of a replayed key (success, refunded, ...).
    status: str
    amount: Decimal
    fee: Decimal
    stamp_duty: Decimal
    total: Decimal
    recipient_name: str
    bank_name: str
    narration: str | None
    created_at: datetime
