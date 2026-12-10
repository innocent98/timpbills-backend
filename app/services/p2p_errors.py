"""Domain errors of user to user transfers, mapped to HTTP once.

The 404 for every recipient that cannot be paid is built in exactly one place
(``http_error`` on ``RecipientNotFound``), so lookup (Task 2) and money
requests (Task 7) return byte-identical bodies and cannot become an oracle
for who has an account.
"""

from decimal import Decimal

from fastapi import HTTPException

from app.services.anchor_money_errors import (
    BALANCE_MOVING_MESSAGE,
    BVN_REQUIRED_MESSAGE,
    PAYMENTS_UNAVAILABLE_MESSAGE,
    WALLET_SPEND_LOCKED_MESSAGE,  # noqa: F401 - re-exported for callers and tests
    AccountFrozen,
    AmountTooLow,
    BalanceMoving,
    LimitExceeded,
    PaymentDeclined,
    PaymentsUnavailable,
    PurchaseInFlight,
    RecipientUnavailable,
    RequestNotOpen,
    SelfTransfer,
    WalletFrozenUntilBvn,
    spend_locked_error,
)
from app.services.narration import NarrationTooLong
from app.services.scan_code import ScanCodeExpired, ScanCodeInvalid
from app.services.wallet_service import InsufficientBalance, WalletSpendLocked

RECIPIENT_NOT_FOUND_MESSAGE = (
    "We could not find a Timpbills account that can receive money with these details."
)
RECIPIENT_EXPIRED_MESSAGE = "Search for the person again."
LOOKUP_LIMIT_MESSAGE = "Too many searches. Please try again later."
ACCOUNT_NOT_READY_MESSAGE = "Sending is not available on your account yet."
# Bank transfers out (phase 6). No dashes in user-facing copy.
BANK_ACCOUNT_NOT_FOUND_MESSAGE = (
    "We could not verify this account. Check the account number and bank."
)
BANK_NOT_SUPPORTED_MESSAGE = "This bank is not supported."
BENEFICIARY_EXPIRED_MESSAGE = "Check the account again."
BANK_UNAVAILABLE_MESSAGE = (
    "The recipient's bank is not available right now. Please try again later."
)
FEE_CHANGED_MESSAGE = "The fee for this transfer has changed. Check the new total and try again."
# Scan to pay (2026-12-10). No dashes in user-facing copy.
SCAN_CODE_INVALID_MESSAGE = "This is not a Timpbills pay code."
SCAN_CODE_EXPIRED_MESSAGE = "This code has expired. Ask for a new one."
SCAN_AMOUNT_TOO_HIGH_MESSAGE = "The most you can ask for is \u20a65,000,000."


class RecipientNotFound(Exception):
    """Every not-reachable recipient: unknown, deleted, inactive, no Anchor
    account, account not active, Paystack wallet, or the caller themselves."""


class RecipientExpired(Exception):
    """recipient_ref is invalid, expired, or bound to a different sender."""


class LookupLimit(Exception):
    """Lookup throttle tripped (per minute, per day, or the miss lock)."""


class AccountNotReady(Exception):
    """The caller is not on Anchor with an active account."""


class SendingFrozenUntilBvn(WalletFrozenUntilBvn, AccountNotReady):
    """L12: the caller's wallet is still on Paystack after the public switch.
    An AccountNotReady too, so every existing handler keeps catching it."""


class SendingBalanceMoving(BalanceMoving, AccountNotReady):
    """The caller's wallet is still on Paystack but its balance is on the way to
    Anchor. An AccountNotReady too, like SendingFrozenUntilBvn."""


class BankAccountNotFound(Exception):
    """Name enquiry found no account for this bank and number (also: a number
    that is not 10 ASCII digits)."""


class BankNotSupported(Exception):
    """The bank code is not in the bank list."""


class BeneficiaryExpired(Exception):
    """beneficiary_ref is invalid, expired, or bound to a different sender."""


class BankUnavailable(Exception):
    """The recipient's bank is not reachable right now. Nothing moved."""


class FeeChanged(Exception):
    """The in-lock fee differs from the fee the user approved. ``preview``
    carries the new figures for the 409 body. Nothing moved."""

    def __init__(self, preview: dict | None = None) -> None:
        self.preview = preview
        super().__init__("fee changed")


class ScanAmountTooHigh(Exception):
    """A request code asked for more than N5,000,000 (N12)."""


def _coded(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def http_error(exc: Exception) -> HTTPException:
    """Map a p2p domain error to its HTTPException (the single mapping)."""
    if isinstance(exc, RecipientNotFound):
        return _coded(404, "RECIPIENT_NOT_FOUND", RECIPIENT_NOT_FOUND_MESSAGE)
    if isinstance(exc, RecipientExpired):
        return _coded(400, "RECIPIENT_EXPIRED", RECIPIENT_EXPIRED_MESSAGE)
    if isinstance(exc, LookupLimit):
        return _coded(429, "LOOKUP_LIMIT", LOOKUP_LIMIT_MESSAGE)
    if isinstance(exc, BalanceMoving):
        return _coded(409, "BALANCE_MOVING", BALANCE_MOVING_MESSAGE)
    if isinstance(exc, WalletFrozenUntilBvn):
        return _coded(403, "BVN_REQUIRED", BVN_REQUIRED_MESSAGE)
    if isinstance(exc, AccountNotReady):
        return _coded(409, "ACCOUNT_NOT_READY", ACCOUNT_NOT_READY_MESSAGE)
    if isinstance(exc, PaymentsUnavailable):
        return _coded(503, "PAYMENTS_UNAVAILABLE", PAYMENTS_UNAVAILABLE_MESSAGE)
    if isinstance(exc, BankAccountNotFound):
        return _coded(404, "BANK_ACCOUNT_NOT_FOUND", BANK_ACCOUNT_NOT_FOUND_MESSAGE)
    if isinstance(exc, BankNotSupported):
        return _coded(422, "BANK_NOT_SUPPORTED", BANK_NOT_SUPPORTED_MESSAGE)
    if isinstance(exc, BeneficiaryExpired):
        return _coded(400, "BENEFICIARY_EXPIRED", BENEFICIARY_EXPIRED_MESSAGE)
    if isinstance(exc, BankUnavailable):
        return _coded(422, "BANK_UNAVAILABLE", BANK_UNAVAILABLE_MESSAGE)
    if isinstance(exc, ScanCodeInvalid):
        return _coded(400, "SCAN_CODE_INVALID", SCAN_CODE_INVALID_MESSAGE)
    if isinstance(exc, ScanCodeExpired):
        return _coded(400, "SCAN_CODE_EXPIRED", SCAN_CODE_EXPIRED_MESSAGE)
    if isinstance(exc, ScanAmountTooHigh):
        return _coded(422, "AMOUNT_TOO_HIGH", SCAN_AMOUNT_TOO_HIGH_MESSAGE)
    if isinstance(exc, FeeChanged):
        err = _coded(409, "FEE_CHANGED", FEE_CHANGED_MESSAGE)
        if exc.preview is not None:
            err.detail["details"] = exc.preview  # type: ignore[index]
        return err
    raise exc


# ── P2P money errors (send, and Task 7 request payment) ─────────────────────
# Copy mirrors phase 4 (bills.py) for the reused codes; a test pins equality.
ACCOUNT_FROZEN_MESSAGE = "Your account is on hold. Please contact support."
PAYMENT_DECLINED_MESSAGE = "This payment could not go through. No money left your account."
INSUFFICIENT_BALANCE_MESSAGE = "Wallet balance is not enough for this purchase"
TX_IN_FLIGHT_MESSAGE = "Transaction is still being processed; retry shortly"
RECIPIENT_UNAVAILABLE_MESSAGE = (
    "We could not send to this account right now. Please try again later."
)
CANNOT_SEND_TO_SELF_MESSAGE = "You cannot send money to yourself."
AMOUNT_TOO_LOW_MESSAGE = "The least you can send is \u20a650."
NARRATION_TOO_LONG_MESSAGE = "Keep your note to 100 characters or fewer."
REQUEST_NOT_OPEN_MESSAGE = "This request is no longer open."
DAILY_LIMIT_REACHED_MESSAGE = "You have reached your daily sending limit."


def naira(value: Decimal) -> str:
    """\u20a6 amount with thousands separators; kobo shown only when not whole."""
    value = Decimal(value).quantize(Decimal("0.01"))
    if value == value.to_integral_value():
        return f"{int(value):,}"
    return f"{value:,.2f}"


def _plain(value: Decimal) -> str:
    return format(Decimal(value).quantize(Decimal("0.01")), "f")


def _limit_error(exc: LimitExceeded) -> HTTPException:
    if exc.kind == "per_transaction":
        message = f"The most you can send at once is \u20a6{naira(exc.limit)}."
        remaining = exc.limit
    else:
        remaining = exc.remaining if exc.remaining is not None else Decimal("0.00")
        if remaining <= 0:
            message = DAILY_LIMIT_REACHED_MESSAGE
        else:
            message = f"You can send \u20a6{naira(remaining)} more today."
    return HTTPException(
        status_code=422,
        detail={
            "code": "TRANSFER_LIMIT_EXCEEDED",
            "message": message,
            "details": {"limit": exc.kind, "remaining": _plain(remaining)},
        },
    )


def p2p_failed_error(code: str | None) -> HTTPException:
    """HTTP error for a ``P2PResult`` that came back ``failed`` (sender tx
    exists and is failed, nothing moved)."""
    if code == "insufficient_balance":
        return p2p_money_http_error(InsufficientBalance())
    if code == "account_frozen":
        return p2p_money_http_error(AccountFrozen())
    if code == "recipient_unavailable":
        return p2p_money_http_error(RecipientUnavailable())
    if code == "payments_unavailable":
        return p2p_money_http_error(PaymentsUnavailable())
    return p2p_money_http_error(PaymentDeclined())


def p2p_money_http_error(exc: Exception) -> HTTPException:
    """The ONE mapping of every error a P2P money movement can raise (L10).
    Shared by POST /transfers/p2p and Task 7's request payment. Bodies carry
    no phone, account number or narration. Re-raises anything unknown."""
    if isinstance(exc, LimitExceeded):
        return _limit_error(exc)
    if isinstance(exc, AmountTooLow):
        return _coded(422, "AMOUNT_TOO_LOW", AMOUNT_TOO_LOW_MESSAGE)
    if isinstance(exc, SelfTransfer):
        return _coded(422, "CANNOT_SEND_TO_SELF", CANNOT_SEND_TO_SELF_MESSAGE)
    if isinstance(exc, NarrationTooLong):
        return _coded(422, "NARRATION_TOO_LONG", NARRATION_TOO_LONG_MESSAGE)
    if isinstance(exc, InsufficientBalance):
        return _coded(402, "INSUFFICIENT_BALANCE", INSUFFICIENT_BALANCE_MESSAGE)
    if isinstance(exc, AccountFrozen):
        return _coded(403, "ACCOUNT_FROZEN", ACCOUNT_FROZEN_MESSAGE)
    if isinstance(exc, PaymentDeclined):
        return _coded(422, "PAYMENT_DECLINED", PAYMENT_DECLINED_MESSAGE)
    if isinstance(exc, WalletSpendLocked):
        return _coded(*spend_locked_error(exc))
    if isinstance(exc, PurchaseInFlight):
        return _coded(409, "TX_IN_FLIGHT", TX_IN_FLIGHT_MESSAGE)
    if isinstance(exc, RecipientUnavailable):
        return _coded(422, "RECIPIENT_UNAVAILABLE", RECIPIENT_UNAVAILABLE_MESSAGE)
    if isinstance(exc, RequestNotOpen):
        return _coded(409, "REQUEST_NOT_OPEN", REQUEST_NOT_OPEN_MESSAGE)
    return http_error(exc)
