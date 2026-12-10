from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.services.scan_code import MAX_CODE_CHARS


class ScanCodeOut(BaseModel):
    kind: Literal["static", "request"]
    code: str
    qr_text: str
    name: str
    amount: Decimal | None
    expires_at: datetime | None


class ScanRequestCodeIn(BaseModel):
    # Naira, at most 2 decimals, greater than zero. Never a float.
    amount: Decimal = Field(gt=0, max_digits=15, decimal_places=2)

    @field_validator("amount", mode="before")
    @classmethod
    def _no_floats(cls, v):
        if isinstance(v, float):
            raise ValueError("amount must be a string")
        return v


class ScanResolveIn(BaseModel):
    # The bare code or the full QR text. Bounded before any decoding; the
    # value is never echoed (a bad code is a coded 400, not a schema error).
    code: str = Field(min_length=1, max_length=MAX_CODE_CHARS + 512)


class ScanResolveOut(BaseModel):
    recipient_ref: str
    name: str
    kind: Literal["static", "request"]
    amount: Decimal | None
    code_expires_at: datetime | None
    expires_in: int
