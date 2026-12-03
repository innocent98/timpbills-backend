import re
from typing import Literal

from pydantic import BaseModel

_LONG_DIGITS = re.compile(r"\d{10,}")


def redact_digits(text: str) -> str:
    """Replace any run of 10 or more digits (BVN, NIN, phone, account number)
    before Anchor-supplied text is stored or logged."""
    return _LONG_DIGITS.sub("[redacted]", text)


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


class CustomerInput(BaseModel):
    first_name: str
    last_name: str
    middle_name: str | None = None
    email: str
    phone_local: str
    address_line1: str
    city: str
    state: str
    postal_code: str | None = None
    user_ref: str  # sent as metadata.timpbills_user_id


VerificationStatus = (
    Literal[
        "unverified",
        "pending",
        "approved",
        "rejected",
        "error",
        "manualReview",
        "reenter_information",
        "awaitingDocument",
    ]
    | str
)


class Customer(BaseModel):
    """Deliberately has no BVN field: Anchor echoes the full BVN on customer reads."""

    id: str
    verification_status: VerificationStatus
    verification_level: str | None = None
    detail: str | None = None


class DepositAccount(BaseModel):
    id: str
    account_name: str
    status: str


class AccountNumber(BaseModel):
    account_number: str
    account_name: str
    bank_name: str
    bank_code: str
    status: str


class InboundTransfer(BaseModel):
    id: str
    type: str
    status: str
    amount_kobo: int
    account_id: str
    reference: str | None = None
    session_id: str | None = None
    source_account_name: str | None = None
    # Held in memory only; the service masks it before storing or logging.
    source_account_number: str | None = None
    source_bank_name: str | None = None
    description: str | None = None
    created_at: str | None = None
