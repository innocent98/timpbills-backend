"""Anchor error types. Messages carry only the HTTP status and a short detail,
never request or response bodies, and never the API key."""


class AnchorError(Exception):
    """Anchor refused the request or returned something unusable."""

    def __init__(self, status: int = 0, detail: str = "") -> None:
        self.status = status
        self.detail = detail
        super().__init__(f"anchor error status={status} detail={detail}")


class AnchorUnavailable(AnchorError):
    """Outcome unknown or retryable: timeout, connection error, 502/503/504."""


class AnchorSendUnknown(AnchorUnavailable):
    """A transfer create was attempted and neither it nor the follow-up lookup
    gave an answer: the money may or may not have moved. A plain
    AnchorUnavailable from the safe sender means nothing was sent."""


class AnchorDuplicateReference(AnchorError):
    """400 whose detail says the reference already exists."""


class AnchorReferenceConflict(AnchorError):
    """A transfer exists under our reference but with a different amount, so it
    is not ours. Never treat it as the result of this send."""


class AnchorBvnInUse(AnchorError):
    """400: another customer in this organization already has this BVN."""


class AnchorEmailInUse(AnchorError):
    """400: a customer with this email already exists in this organization."""


class AnchorKycRequired(AnchorError):
    """The customer has not reached the KYC level the product needs
    (400 "does not meet the KYC requirements" or 412)."""


class AnchorKycAlreadySubmitted(AnchorError):
    """400: KYC was already submitted, so the customer can no longer be edited."""


class AnchorMasterUnfunded(AnchorError):
    """400 "Insufficient balance" on the verify call: Anchor charges the
    master account for each KYC check and it cannot cover it."""
