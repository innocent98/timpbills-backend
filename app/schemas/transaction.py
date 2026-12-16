from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, Field


class TransactionView(BaseModel):
    reference: str
    type: str
    status: str
    amount: Decimal
    fee: Decimal
    currency: str
    created_at: datetime
    # Spending category: the sender's pick on a transfer, "bills" for bills, else null.
    category: str | None = None
    # History title set by the backend: savings pocket rows only ("Saved to
    # Rent", "Moved from Rent"); null for every other type.
    label: str | None = None
    meta: dict = {}


class TransactionListResponse(BaseModel):
    items: list[TransactionView]
    total: int


class TransactionEventView(BaseModel):
    at: datetime
    from_status: str | None = None
    to_status: str
    reason: str | None = None
    context: dict = {}


class TransactionEventsResponse(BaseModel):
    items: list[TransactionEventView]


class SpendDay(BaseModel):
    date: str
    # "in" is a Python keyword: the wire name is set by the alias.
    money_in: str = Field(alias="in")
    money_out: str = Field(alias="out")

    model_config = {"populate_by_name": True}


class SpendCategory(BaseModel):
    category: str
    out: str


class SpendSummaryResponse(BaseModel):
    from_: str = Field(alias="from")
    to: str
    currency: str
    money_in: str
    money_out: str
    days: list[SpendDay] | None
    by_category: list[SpendCategory]

    model_config = {"populate_by_name": True}
