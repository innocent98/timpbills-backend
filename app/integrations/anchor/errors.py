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


class AnchorDuplicateReference(AnchorError):
    """400 whose detail says the reference already exists."""


class AnchorReferenceConflict(AnchorError):
    """A transfer exists under our reference but with a different amount, so it
    is not ours. Never treat it as the result of this send."""
