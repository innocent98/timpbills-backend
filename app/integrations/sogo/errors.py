"""Sogo error types. Messages carry only the error code and HTTP status,
never response bodies (they can hold gift card codes)."""


class SogoTemporaryError(Exception):
    """Outcome unknown or retryable (timeout, 5xx, 429, 409 in progress)."""

    def __init__(self, code: str | None = None, http_status: int = 0) -> None:
        self.code = code
        self.http_status = http_status
        super().__init__(f"sogo temporary error code={code} status={http_status}")


class SogoPermanentError(Exception):
    """Sogo definitively refused the request."""

    def __init__(self, code: str | None = None, http_status: int = 0) -> None:
        self.code = code
        self.http_status = http_status
        super().__init__(f"sogo permanent error code={code} status={http_status}")


class SogoNotFound(SogoPermanentError):
    """404: the transaction (or resource) does not exist."""

    def __init__(self, code: str | None = None, http_status: int = 404) -> None:
        super().__init__(code, http_status)
