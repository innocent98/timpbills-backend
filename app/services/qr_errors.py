"""Timpbills QR errors, mapped to HTTP in one place (``qr_http_error``).

Customer copy: no dashes. Errors shared with Send to Timpbills (self, too low,
not found, in flight, lookup limit) keep their p2p codes and are mapped by
``p2p_money_http_error`` instead.
"""

from fastapi import HTTPException

from app.services.scan_code import QrUnavailable, ScanCodeInvalid

__all__ = [
    "BusinessNameBlocked",
    "BusinessNameInvalid",
    "BusinessNameLimit",
    "BusinessNotSet",
    "QrAmountMismatch",
    "QrBusinessUnavailable",
    "QrCodeInactive",
    "QrRequestCancelled",
    "QrRequestLimit",
    "QrRequestNotFound",
    "QrRequestNotOpen",
    "QrRequestPaid",
    "QrResetLimit",
    "QrTierRequired",
    "QrUnavailable",
    "ScanAmountTooHigh",
    "ScanCodeExpired",
    "ScanCodeInvalid",
    "QR_ERRORS",
    "qr_http_error",
]


class ScanCodeExpired(Exception):
    pass


class QrCodeInactive(Exception):
    """A reset (old epoch) personal or business code, a removed or cleared
    business name, or business QR switched off."""


class QrRequestPaid(Exception):
    pass


class QrRequestCancelled(Exception):
    pass


class QrRequestNotFound(Exception):
    pass


class QrRequestNotOpen(Exception):
    """Cancel of a request that is no longer pending."""


class QrAmountMismatch(Exception):
    pass


class ScanAmountTooHigh(Exception):
    pass


class QrRequestLimit(Exception):
    def __init__(self, kind: str) -> None:  # "open" or "daily"
        super().__init__(kind)
        self.kind = kind


class QrResetLimit(Exception):
    pass


class QrBusinessUnavailable(Exception):
    pass


class QrTierRequired(Exception):
    pass


class BusinessNameInvalid(Exception):
    pass


class BusinessNameBlocked(Exception):
    pass


class BusinessNameLimit(Exception):
    pass


class BusinessNotSet(Exception):
    pass


class MerchantNotAvailable(Exception):
    """No business of the caller's can take merchant payments now (none, not
    verified, not active, or its account cannot receive). Neutral."""


_TABLE: dict[type, tuple[int, str, str]] = {
    ScanCodeInvalid: (400, "SCAN_CODE_INVALID", "This is not a Timpbills pay code."),
    ScanCodeExpired: (400, "SCAN_CODE_EXPIRED", "This code has expired. Ask for a new one."),
    QrCodeInactive: (400, "QR_CODE_INACTIVE", "This code is no longer active."),
    QrRequestPaid: (409, "QR_REQUEST_PAID", "This request has already been paid."),
    QrRequestCancelled: (409, "QR_REQUEST_CANCELLED", "This request was cancelled."),
    QrRequestNotFound: (404, "QR_REQUEST_NOT_FOUND", "We could not find that request."),
    QrRequestNotOpen: (409, "QR_REQUEST_NOT_OPEN", "This request can no longer be cancelled."),
    QrAmountMismatch: (422, "QR_AMOUNT_MISMATCH", "Pay the exact amount on the request."),
    ScanAmountTooHigh: (422, "AMOUNT_TOO_HIGH", "The most you can ask for is ₦5,000,000."),
    QrResetLimit: (
        429,
        "QR_RESET_LIMIT",
        "You have reset your code too many times today. Try again tomorrow.",
    ),
    QrBusinessUnavailable: (
        403,
        "QR_BUSINESS_UNAVAILABLE",
        "Business QR is not available yet.",
    ),
    QrTierRequired: (403, "TIER_REQUIRED", "Verify your BVN to use a business QR."),
    BusinessNameInvalid: (
        422,
        "BUSINESS_NAME_INVALID",
        "Use 3 to 40 letters, numbers or spaces for your business name.",
    ),
    BusinessNameBlocked: (
        422,
        "BUSINESS_NAME_BLOCKED",
        "This business name is not allowed. Choose another name.",
    ),
    BusinessNameLimit: (
        429,
        "BUSINESS_NAME_LIMIT",
        "You have changed your business name too many times today.",
    ),
    BusinessNotSet: (404, "BUSINESS_NOT_SET", "Set a business name first."),
    MerchantNotAvailable: (
        404,
        "MERCHANT_NOT_AVAILABLE",
        "Your business cannot take payments yet.",
    ),
    QrUnavailable: (
        503,
        "QR_UNAVAILABLE",
        "Scan to pay is not available right now. Please try again later.",
    ),
}
_REQUEST_LIMIT_MESSAGES = {
    "open": "You have too many open requests. Wait for some to be paid or cancel them.",
    "daily": "You have reached today's request limit.",
}

QR_ERRORS: tuple[type[Exception], ...] = (*_TABLE, QrRequestLimit)


def qr_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, QrRequestLimit):
        return HTTPException(
            status_code=429,
            detail={"code": "QR_REQUEST_LIMIT", "message": _REQUEST_LIMIT_MESSAGES[exc.kind]},
        )
    for cls, (status, code, message) in _TABLE.items():
        if isinstance(exc, cls):
            return HTTPException(status_code=status, detail={"code": code, "message": message})
    raise exc
