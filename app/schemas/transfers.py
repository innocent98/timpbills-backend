import re
from typing import Literal

from pydantic import BaseModel, model_validator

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
