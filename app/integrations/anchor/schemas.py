from typing import Literal

from pydantic import BaseModel

TransferStatus = Literal["PENDING", "COMPLETED", "FAILED", "REVERSED"]


class TransferResult(BaseModel):
    id: str
    reference: str
    status: TransferStatus
    amount_kobo: int
    failure_reason: str | None = None
    kind: Literal["BOOK", "NIP"]


class Balance(BaseModel):
    available_kobo: int
    ledger_kobo: int
    hold_kobo: int
    pending_kobo: int


class OrgAccount(BaseModel):
    id: str
    account_type: str
