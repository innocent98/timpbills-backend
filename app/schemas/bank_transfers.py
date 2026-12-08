"""Schemas of the bank transfer lookup endpoints (phase 6)."""

import re
from typing import Literal

from pydantic import BaseModel, field_validator

_ACCOUNT_NUMBER = re.compile(r"[0-9]{10}")
_BANK_CODE = re.compile(r"[A-Za-z0-9]{1,12}")


class BankOut(BaseModel):
    code: str
    name: str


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


class BankRouteResponse(BaseModel):
    route: Literal["bank"]
    beneficiary_ref: str
    account_name: str
    bank_name: str
    expires_in: int


class TimpbillsRouteResponse(BaseModel):
    route: Literal["timpbills"]
    recipient_ref: str
    name: str
    expires_in: int
