from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class MoneyRequestCreate(BaseModel):
    recipient_ref: str = Field(min_length=1, max_length=2000)
    # Naira, at most 2 decimals, greater than zero. Never a float.
    amount: Decimal = Field(gt=0, max_digits=15, decimal_places=2)
    # No raw cap here: a schema error would echo the text. The 100 character
    # rule is enforced after cleaning, as NARRATION_TOO_LONG.
    narration: str | None = None

    @field_validator("amount", mode="before")
    @classmethod
    def _no_floats(cls, v):
        if isinstance(v, float):
            raise ValueError("amount must be a string")
        return v


class MoneyRequestOut(BaseModel):
    id: str
    status: str
    amount: Decimal
    narration: str | None
    other_party_name: str
    direction: Literal["incoming", "outgoing"]
    expires_at: datetime
    created_at: datetime
