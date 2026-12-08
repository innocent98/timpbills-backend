"""Domain errors of user to user transfers, mapped to HTTP once.

The 404 for every recipient that cannot be paid is built in exactly one place
(``http_error`` on ``RecipientNotFound``), so lookup (Task 2) and money
requests (Task 7) return byte-identical bodies and cannot become an oracle
for who has an account.
"""

from fastapi import HTTPException

from app.services.anchor_money_errors import PaymentsUnavailable

RECIPIENT_NOT_FOUND_MESSAGE = (
    "We could not find a Timpbills account that can receive money with these details."
)
RECIPIENT_EXPIRED_MESSAGE = "Search for the person again."
LOOKUP_LIMIT_MESSAGE = "Too many searches. Please try again later."
ACCOUNT_NOT_READY_MESSAGE = "Sending is not available on your account yet."


class RecipientNotFound(Exception):
    """Every not-reachable recipient: unknown, deleted, inactive, no Anchor
    account, account not active, Paystack wallet, or the caller themselves."""


class RecipientExpired(Exception):
    """recipient_ref is invalid, expired, or bound to a different sender."""


class LookupLimit(Exception):
    """Lookup throttle tripped (per minute, per day, or the miss lock)."""


class AccountNotReady(Exception):
    """The caller is not on Anchor with an active account."""


def _coded(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def http_error(exc: Exception) -> HTTPException:
    """Map a p2p domain error to its HTTPException (the single mapping)."""
    from app.api.v1.endpoints.bills import PAYMENTS_UNAVAILABLE_MESSAGE  # noqa: PLC0415

    if isinstance(exc, RecipientNotFound):
        return _coded(404, "RECIPIENT_NOT_FOUND", RECIPIENT_NOT_FOUND_MESSAGE)
    if isinstance(exc, RecipientExpired):
        return _coded(400, "RECIPIENT_EXPIRED", RECIPIENT_EXPIRED_MESSAGE)
    if isinstance(exc, LookupLimit):
        return _coded(429, "LOOKUP_LIMIT", LOOKUP_LIMIT_MESSAGE)
    if isinstance(exc, AccountNotReady):
        return _coded(409, "ACCOUNT_NOT_READY", ACCOUNT_NOT_READY_MESSAGE)
    if isinstance(exc, PaymentsUnavailable):
        return _coded(503, "PAYMENTS_UNAVAILABLE", PAYMENTS_UNAVAILABLE_MESSAGE)
    raise exc
