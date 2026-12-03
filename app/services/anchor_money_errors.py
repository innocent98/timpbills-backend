"""Domain errors of the Anchor money path. The endpoints (Task 4) map them:

* ``PaymentsUnavailable``  -> 503 ``PAYMENTS_UNAVAILABLE`` (nothing moved)
* ``AccountFrozen``        -> 403 ``ACCOUNT_FROZEN``
* ``PaymentDeclined``      -> 422 ``PAYMENT_DECLINED``
* ``PurchaseInFlight``     -> 409 ``TX_IN_FLIGHT``
* ``InsufficientBalance`` / ``WalletSpendLocked`` (wallet_service) are reused.
"""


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
