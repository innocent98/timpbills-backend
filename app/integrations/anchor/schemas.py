import re
from typing import Literal

from pydantic import BaseModel, SecretStr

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
    # relationships.account / relationships.destinationAccount of a book transfer.
    source_account_id: str | None = None
    destination_account_id: str | None = None
    created_at: str | None = None
    # NIP only: relationships.counterParty, and the NIBSS session id (present
    # only once COMPLETED).
    counterparty_id: str | None = None
    session_id: str | None = None
    # Set only by send_book_transfer_safely: the attempt number whose reference
    # (`{base}-a{n}`) produced this result.
    attempt: int | None = None


class Bank(BaseModel):
    """One entry of GET /banks. ``code`` is the NIP code (attributes.nipCode);
    cbnCode is optional and unused."""

    code: str
    name: str


class AccountDetail(BaseModel):
    """Name enquiry answer. Held in memory only; never logged."""

    bank_code: str
    bank_name: str
    account_name: str
    account_number: str


class Counterparty(BaseModel):
    id: str
    account_name: str
    bank_code: str | None = None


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


class AnchorTransaction(BaseModel):
    """A ledger transaction. ``payment_id`` is set only for NIP settlements."""

    id: str
    type: str
    transaction_type: str | None = None
    direction: str | None = None
    amount_kobo: int | None = None
    account_id: str | None = None
    payment_id: str | None = None
    # Best effort (the return shape is unverified): used only to recognise a
    # credit that belongs to one of our own NIP transfers.
    reference: str | None = None
    transfer_id: str | None = None
    session_id: str | None = None
    created_at: str | None = None


class PaymentSettlement(BaseModel):
    id: str
    amount_kobo: int
    settled_amount_kobo: int
    status: str


class AnchorPayment(BaseModel):
    """An inbound bank transfer into a virtual NUBAN. ``settlements`` is filled
    only when fetched with ``include=PaymentSettlement``; a list response
    carries ``settlement_ids`` alone."""

    id: str
    type: str | None = None
    amount_kobo: int
    fee_kobo: int
    account_id: str  # settlementAccount: the deposit account the money lands in
    reference: str | None = None
    narration: str | None = None
    paid_at: str | None = None
    created_at: str | None = None
    currency: str | None = None
    session_id: str | None = None  # tolerant parse; unverified
    # Held in memory only; the service masks the number and never logs any of them.
    counter_party_name: str | None = None
    counter_party_account: str | None = None
    counter_party_bank: str | None = None
    settlement_ids: list[str] = []
    settlements: list[PaymentSettlement] = []


# ── Cards (plan 2026-12-10-virtual-cards, Task C1) ─────────────────────────
# Shapes follow Anchor's card pages (create-card, manage-cards, card-transfers,
# card-payments-2), re-read 2026-12-10. No card sandbox capture exists yet
# (question A2), so every parser reads defensively and Task C11 pins them.

CardTransferStatus = Literal["PENDING", "COMPLETED", "FAILED"]
CardTransferDirection = Literal["fund", "unfund"]


class AnchorCard(BaseModel):
    """A card as Anchor reports it. Never holds a PAN, CVV, expiry or PIN:
    only Anchor's id, ``last4`` and the masked PAN (decision C7)."""

    id: str
    # Upper case. Create answers ``status``, manage answers ``cardStatus``
    # (PENDING, ACTIVE, INACTIVE; the value after cancel is question A6).
    status: str
    description: str | None = None
    currency: str | None = None
    product_name: str | None = None
    last4: str | None = None
    masked_pan: str | None = None
    # Card balance in minor units, when the answer carries one.
    available_kobo: int | None = None
    ledger_kobo: int | None = None
    customer_id: str | None = None
    account_id: str | None = None


class CardTransferResult(BaseModel):
    id: str
    reference: str
    status: CardTransferStatus
    direction: CardTransferDirection | None = None
    amount_kobo: int
    failure_reason: str | None = None
    card_id: str | None = None


class CardPayment(BaseModel):
    """One card payment (read model). Amounts are minor units as Anchor sends
    them ("10000 means USD 100.00"); the service converts to naira once."""

    id: str
    card_id: str | None = None
    # AUTHORIZED, SETTLED, VOIDED, REVERSED, REFUND_REQUESTED, REFUNDED, DECLINED
    status: str
    currency: str | None = None
    amount_kobo: int
    settled_kobo: int | None = None
    refunded_kobo: int | None = None
    reversed_kobo: int | None = None
    merchant_name: str | None = None
    merchant_category_code: str | None = None
    merchant_country: str | None = None
    decline_reason: str | None = None
    transaction_date: str | None = None


class RevealToken(BaseModel):
    """A short lived pass the app uses to fetch card details straight from
    Anchor. Held in memory only: never stored, logged or sent to Sentry."""

    token: SecretStr
    expires_at: str | None = None
    expires_in_seconds: int | None = None
