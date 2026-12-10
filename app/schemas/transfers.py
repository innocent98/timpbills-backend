import re
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.services.spend_categories import TransferCategory
from app.utils.phone import InvalidPhoneFormat, normalize_to_e164

_ACCOUNT_NUMBER = re.compile(r"[0-9]{10}")


class P2PLookupRequest(BaseModel):
    type: Literal["phone", "account_number"]
    value: str

    @model_validator(mode="after")
    def _normalise(self) -> "P2PLookupRequest":
        raw = self.value.strip()
        if self.type == "phone":
            try:
                self.value = normalize_to_e164(raw)
            except InvalidPhoneFormat:
                raise ValueError("invalid phone number") from None
        else:
            if not _ACCOUNT_NUMBER.fullmatch(raw):
                raise ValueError("account number must be 10 digits")
            self.value = raw
        return self


class P2PLookupResponse(BaseModel):
    recipient_ref: str
    name: str
    expires_in: int


class P2PSendRequest(BaseModel):
    recipient_ref: str = Field(min_length=1, max_length=2000)
    # Naira, at most 2 decimals, greater than zero. Never a float.
    amount: Decimal = Field(gt=0, max_digits=15, decimal_places=2)
    # No raw cap here: a schema error would echo the text. The 100 character
    # rule is enforced after cleaning, as NARRATION_TOO_LONG.
    narration: str | None = None
    # What the money is for; kept on the transaction, never part of the idempotency hash.
    category: TransferCategory | None = None

    @field_validator("amount", mode="before")
    @classmethod
    def _no_floats(cls, v):
        if isinstance(v, float):
            raise ValueError("amount must be a string")
        return v


class P2PSendResponse(BaseModel):
    reference: str
    status: str
    amount: Decimal
    recipient_name: str
    narration: str | None
    created_at: datetime


class RecentRecipientOut(BaseModel):
    recipient_ref: str
    name: str
    phone_masked: str
    account_number: str | None
    last_sent_at: datetime


class RecentRecipientsResponse(BaseModel):
    recipients: list[RecentRecipientOut]
