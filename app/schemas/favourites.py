"""Schemas of the favourites endpoints."""

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

_ACCOUNT_NUMBER = re.compile(r"[0-9]{10}")
_BANK_CODE = re.compile(r"[A-Za-z0-9]{1,10}")
MAX_NAME = 120


def clean_name(value: str) -> str:
    """Collapse whitespace; refuse empty, over-long or control-character names."""
    cleaned = " ".join(value.split())
    if not cleaned or len(cleaned) > MAX_NAME or not cleaned.isprintable():
        raise ValueError("invalid name")
    return cleaned


class FavouriteCreate(BaseModel):
    kind: Literal["timpbills", "bank"]
    # timpbills: the ref from a lookup, bank resolve or recents row.
    recipient_ref: str | None = Field(default=None, min_length=1, max_length=2000)
    # bank, verified: the ref from POST /transfers/bank/resolve.
    beneficiary_ref: str | None = Field(default=None, min_length=1, max_length=2000)
    # bank, typed: all three required. ``name`` is a label the owner chose.
    account_number: str | None = None
    bank_code: str | None = None
    name: str | None = None

    @field_validator("account_number")
    @classmethod
    def _account(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not _ACCOUNT_NUMBER.fullmatch(v):  # ASCII digits only, never \d
            raise ValueError("account number must be 10 digits")
        return v

    @field_validator("bank_code")
    @classmethod
    def _bank(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not _BANK_CODE.fullmatch(v):
            raise ValueError("invalid bank code")
        return v

    @field_validator("name")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        return None if v is None else clean_name(v)

    @model_validator(mode="after")
    def _shape(self) -> "FavouriteCreate":
        typed = (self.account_number, self.bank_code)
        if self.kind == "timpbills":
            if self.recipient_ref is None:
                raise ValueError("recipient_ref is required")
            if self.beneficiary_ref is not None or any(v is not None for v in typed):
                raise ValueError("a timpbills favourite takes only recipient_ref")
            return self
        if self.recipient_ref is not None:
            raise ValueError("a bank favourite does not take recipient_ref")
        if self.beneficiary_ref is not None:
            if any(v is not None for v in typed):
                raise ValueError("send beneficiary_ref or the account fields, not both")
            return self
        if self.account_number is None or self.bank_code is None or self.name is None:
            raise ValueError("account_number, bank_code and name are required")
        return self


class FavouriteOut(BaseModel):
    id: str
    kind: Literal["timpbills", "bank"]
    name: str
    account_number: str | None
    bank_code: str | None
    bank_name: str | None
    # timpbills only: a fresh signed ref that sends without a lookup.
    recipient_ref: str | None
    # bank only: our hosted logo for bank_code, or null (show initials). Read time.
    logo_url: str | None = None


class FavouritesResponse(BaseModel):
    favourites: list[FavouriteOut]


class FavouriteDeleted(BaseModel):
    id: str
    deleted: Literal[True] = True
