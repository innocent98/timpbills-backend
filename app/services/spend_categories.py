"""Spending categories: what a transaction was for, as the Home and Transactions
screens group it.

A transfer carries the category the sender picked (``Transaction.category``,
one of ``TRANSFER_CATEGORIES``). Everything else is categorised by type when it
is read, so old rows need no backfill and the rule can change in one place.
"""

from decimal import Decimal
from typing import Literal

from app.db.models._enums import TransactionStatus, TransactionType

TRANSFER_CATEGORIES = (
    "food",
    "transport",
    "bills",
    "family",
    "shopping",
    "rent",
    "business",
    "other",
)
TransferCategory = Literal[
    "food", "transport", "bills", "family", "shopping", "rent", "business", "other"
]
FEES = "fees"  # transfer fees and levies; only ever appears in a summary

_T = TransactionType
_TRANSFER_TYPES = {_T.p2p_sent, _T.bank_transfer}
_BILL_TYPES = {
    _T.airtime,
    _T.data,
    _T.electricity,
    _T.cable,
    _T.education,
    _T.international_airtime,
    _T.epin,
    _T.flight,
}

# Money in: credits the user can spend. Refund rows are not income (the refunded
# original is dropped from "out" instead, so the pair nets to nothing).
IN_TYPES = (_T.wallet_funding, _T.p2p_received, _T.reward)
# Money out: every debit that is not a refunded or failed one.
OUT_TYPES = (
    _T.p2p_sent,
    _T.bank_transfer,
    _T.transfer_fee,
    _T.levy,
    _T.reward_clawback,
    *_BILL_TYPES,
    _T.gift_card,
    _T.betting_funding,
)
# In: only settled credits. Out: also money that is held while it settles.
IN_STATUSES = (TransactionStatus.success,)
OUT_STATUSES = (
    TransactionStatus.pending,
    TransactionStatus.processing,
    TransactionStatus.success,
    TransactionStatus.refund_failed,  # the refund did not happen: the money is gone
)


def category_for(type_: TransactionType, stored: str | None) -> str | None:
    """The category shown on a transaction row. ``None`` when unknown or n/a."""
    if type_ in _TRANSFER_TYPES:
        return stored if stored in TRANSFER_CATEGORIES else None
    if type_ in _BILL_TYPES:
        return "bills"
    if type_ == _T.gift_card:
        return "shopping"
    return None


def summary_bucket(type_: TransactionType, stored: str | None) -> str:
    """The by_category bucket of a money-out row."""
    if type_ in (_T.transfer_fee, _T.levy):
        return FEES
    return category_for(type_, stored) or "other"


def money(value: Decimal) -> str:
    return str(Decimal(value).quantize(Decimal("0.01")))
