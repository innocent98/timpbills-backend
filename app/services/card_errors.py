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


# ── money between the wallet and the card (Task C4) ─────────────────────────


class CardAmountTooLow(CardError):
    status, code = 422, "AMOUNT_TOO_LOW"
    message = "This amount is below the smallest amount you can add to your card."


class CardMonthlyLimit(CardError):
    """Decision C6: at most ``card_monthly_funding_limit`` added per month."""

    status, code = 422, "CARD_MONTHLY_LIMIT"
    message = "This is more than you can add to your card this month."


class CardBalanceLimit(CardError):
    """Decision C9: balance plus card stay within the tier balance limit."""

    status, code = 422, "BALANCE_LIMIT"
    message = "Your balance and card together are above your account limit. Upgrade your account to add more."


class CardBalanceTooLow(CardError):
    """Moving money back: more than the card holds."""

    status, code = 402, "INSUFFICIENT_BALANCE"
    message = "Your card balance is not enough for this."


class CardFundingFailed(CardError):
    status, code = 422, "CARD_FUNDING_FAILED"
    message = "We could not add money to your card. Nothing left your balance."


class CardUnfundingFailed(CardError):
    status, code = 422, "CARD_UNFUNDING_FAILED"
    message = "We could not move money back to your balance. Your card balance has not changed."


class CardBadCursor(CardError):
    status, code = 422, "INVALID_CURSOR"
    message = "This list could not be loaded. Please refresh and try again."


# ── freeze and close (Task C6) ──────────────────────────────────────────────


class CardUnfreezeRefused(CardError):
    """Anchor kept the card frozen ("not every frozen card is eligible")."""

    status, code = 409, "UNFREEZE_REFUSED"
    message = "We could not unfreeze your card right now. Please contact support."


# ── showing the card details (Task C7) ──────────────────────────────────────


class CardRevealStalePin(CardError):
    """The PIN token is older than a minute, or already opened the details."""

    status, code = 401, "PIN_TOKEN_STALE"
    message = "Enter your PIN again to see your card details."


class CardRevealLimit(CardError):
    status, code = 429, "CARD_REVEAL_LIMIT"
    message = "You have viewed your card details too many times. Please try again later."
