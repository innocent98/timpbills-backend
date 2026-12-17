"""Domain errors of the Anchor money path. The endpoints (Task 4) map them:

* ``PaymentsUnavailable``  -> 503 ``PAYMENTS_UNAVAILABLE`` (nothing moved)
* ``AccountFrozen``        -> 403 ``ACCOUNT_FROZEN``
* ``PaymentDeclined``      -> 422 ``PAYMENT_DECLINED``
* ``PurchaseInFlight``     -> 409 ``TX_IN_FLIGHT``
* ``InsufficientBalance`` / ``WalletSpendLocked`` (wallet_service) are reused.
"""

from decimal import Decimal

PAYMENTS_UNAVAILABLE_MESSAGE = (
    "Payments are paused for a moment. No money left your account. Please try again shortly."
)


BVN_REQUIRED_MESSAGE = "Verify your BVN to use your balance. Your money is safe."
BALANCE_MOVING_MESSAGE = (
    "We are moving your balance to your new account. This usually takes a few minutes."
)
# Trigger-neutral: a bank credit, a refund or the move of the old balance to
# the new account (no new money) can all lock the wallet.
WALLET_SPEND_LOCKED_MESSAGE = (
    "Your wallet is on hold because your balance is above your KYC limit. "
    "Upgrade your KYC to spend from your wallet."
)
CARD_FUNDING_RETIRED_MESSAGE = "Card top up is no longer available. Add money by bank transfer."


class WalletFrozenUntilBvn(Exception):
    """L12: public switch is on and this wallet is still on Paystack. It keeps
    receiving credits but cannot spend until the user opens an Anchor account.
    Mapped to 403 ``BVN_REQUIRED``. Raised before any tx row or money exists."""


class BalanceMoving(WalletFrozenUntilBvn):
    """The wallet is still on Paystack but the user already has (or is getting)
    an Anchor account, so the balance move is on its way. Mapped to 409
    ``BALANCE_MOVING``; a subclass so existing catches still see a frozen wallet."""


class PaymentsUnavailable(Exception):
    """The Anchor rail is off (ANCHOR_ENABLED, kill switch) or unreachable
    before anything was sent. No money moved."""


class AccountFrozen(Exception):
    """Anchor refused the debit because the user's account is frozen."""


class PaymentDeclined(Exception):
    """Anchor refused the debit for a reason the user cannot act on."""


class PurchaseInFlight(Exception):
    """Another money movement by this user holds the per-user lock."""


class BookRaceLost(Exception):
    """A concurrent writer won the credit-key race inside WalletService, which
    rolls back the WHOLE session. Nothing staged survives: retry from scratch
    (the fast path then finds the winner)."""


# ── user to user transfers (phase 5) ────────────────────────────────────────
# Mapped by the P2P endpoints (Task 4):
#   LimitExceeded        -> 422 TRANSFER_LIMIT_EXCEEDED (details: kind, remaining)
#   AmountTooLow         -> 422 AMOUNT_TOO_LOW
#   SelfTransfer         -> 422 CANNOT_SEND_TO_SELF
#   RecipientUnavailable -> 422 RECIPIENT_UNAVAILABLE (Anchor refused the destination)


class LimitExceeded(Exception):
    """N1 / L9: over the per-transfer or the shared daily outbound limit.
    ``kind`` is ``per_transaction`` or ``daily``; ``limit`` is the cap that was
    hit and ``remaining`` what is left today (daily kind only)."""

    def __init__(self, kind: str, *, limit: Decimal, remaining: Decimal | None = None) -> None:
        super().__init__(kind)
        self.kind = kind
        self.limit = limit
        self.remaining = remaining


class AmountTooLow(Exception):
    """Below the minimum transfer (₦100)."""


class SelfTransfer(Exception):
    """Sender and recipient are the same user."""


class RecipientUnavailable(Exception):
    """Anchor refused the destination account (frozen). Nothing moved."""


class RequestNotOpen(Exception):
    """The money request being paid is missing, not for these parties and this
    amount, not pending, expired, or already being paid (409 REQUEST_NOT_OPEN,
    "This request is no longer open.")."""


def spend_locked_error(exc: Exception) -> tuple[int, str, str]:
    """(status, code, message) for a ``WalletSpendLocked``. While a migration
    credit is outstanding the user did nothing wrong: 409 BALANCE_MOVING. Only an
    over-cap lock keeps 423 and the KYC copy. One place for bills, gift cards
    and P2P."""
    from app.db.models._enums import SpendLockReason  # noqa: PLC0415
    from app.services.transaction_gate import GateRefusal  # noqa: PLC0415
    from app.services.user_access_errors import (  # noqa: PLC0415
        ACCOUNT_RESTRICTED_CODE,
        ACCOUNT_RESTRICTED_MESSAGE,
    )
    from app.services.wallet_service import AccountRestricted  # noqa: PLC0415

    if isinstance(exc, GateRefusal):
        # AML 6b: held (423), blocked (422) or step-up (428). The body's
        # ``details`` come from ``spend_locked_details``.
        return exc.status, exc.code, exc.message
    if isinstance(exc, AccountRestricted):
        return 423, ACCOUNT_RESTRICTED_CODE, ACCOUNT_RESTRICTED_MESSAGE
    if getattr(exc, "reason", None) is SpendLockReason.migrating:
        return 409, "BALANCE_MOVING", BALANCE_MOVING_MESSAGE
    return 423, "WALLET_SPEND_LOCKED", WALLET_SPEND_LOCKED_MESSAGE


def spend_locked_details(exc: Exception) -> dict | None:
    """The ``details`` of a spend-lock refusal: only the transaction gate's
    refusals carry any (the held payment's reference, or the step-up token)."""
    return getattr(exc, "details", None) or None
