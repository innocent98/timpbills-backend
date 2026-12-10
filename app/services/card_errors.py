"""Card errors and their customer facing answers (virtual cards plan 4.4).

Every message is plain and neutral: no AML words (tipping off is forbidden)
and no dashes. The endpoint maps each error to ``{"code", "message"}`` with
the status here.
"""

from __future__ import annotations


class CardError(Exception):
    status = 400
    code = "CARD_ERROR"
    message = "Something went wrong with your card. Please try again."

    def __init__(self, details: dict | None = None) -> None:
        super().__init__(self.code)
        self.details = details


class CardsDisabled(CardError):
    status, code = 403, "FEATURE_DISABLED"
    message = "Virtual cards are not available yet."


class CardNotEligible(CardError):
    status, code = 403, "CARD_NOT_ELIGIBLE"
    message = "You cannot get a virtual card yet."


class CardExists(CardError):
    status, code = 409, "CARD_EXISTS"
    message = "You already have a virtual card."


class CardNotFound(CardError):
    status, code = 404, "CARD_NOT_FOUND"
    message = "We could not find that card."


class CardNotActive(CardError):
    status, code = 409, "CARD_NOT_ACTIVE"
    message = "This card cannot be used right now."


class CardUnavailable(CardError):
    """A compliance freeze. Neutral on purpose (plan 4.8)."""

    status, code = 423, "CARD_UNAVAILABLE"
    message = "Your card is not available right now. Please contact support."


class CardInsufficientBalance(CardError):
    status, code = 402, "INSUFFICIENT_BALANCE"
    message = "Your balance is not enough for this."


class CardProviderUnavailable(CardError):
    status, code = 503, "CARD_PROVIDER_UNAVAILABLE"
    message = "Cards are not available right now. Please try again later."


class CardBusy(CardError):
    status, code = 409, "CARD_BUSY"
    message = "Another card request is in progress. Please try again in a moment."
