import math
import time

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded

from app.core.logger import log
from app.services.user_access_errors import (
    ACCOUNT_SUSPENDED_CODE,
    ACCOUNT_SUSPENDED_MESSAGE,
    AccountSuspended,
)


def _retry_after_seconds(request: Request) -> int | None:
    """Seconds until the exceeded window resets, from slowapi's own stats."""
    limiter = getattr(request.app.state, "limiter", None)
    hit = getattr(request.state, "view_rate_limit", None)
    if limiter is None or not hit:
        return None
    try:
        reset_at, _remaining = limiter.limiter.get_window_stats(hit[0], *hit[1])
        return int(max(1, math.ceil(reset_at - time.time())))
    except Exception:  # noqa: BLE001 - header is best-effort; never mask the 429
        log.warning("Could not compute Retry-After for rate-limited request")
        return None


# Fields whose submitted value must never come back in a 422 body.
_PII_FIELDS = frozenset(
    {"narration", "note", "value", "recipient_ref", "account_number", "beneficiary_ref", "bvn", "nin", "password", "text_value"}
)


def _scrub_pii_inputs(errors: list[dict]) -> list[dict]:
    """Drop the echoed `input` from errors on, or carrying, an `id_number`
    (a BVN/NIN) so a malformed ID never comes back in a 422 body."""
    scrubbed = []
    for err in errors:
        value = err.get("input")
        raw = isinstance(value, (str, bytes)) and "id_number" in str(value)
        if raw or tuple(err.get("loc", ())) == ("body",) or "id_number" in err.get("loc", ()) or (
            _PII_FIELDS.intersection(err.get("loc", ()))
        ) or (
            isinstance(value, dict)
            and ("id_number" in value or _PII_FIELDS.intersection(value))
        ):
            err = {k: v for k, v in err.items() if k != "input"}
        scrubbed.append(err)
    return scrubbed


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(RateLimitExceeded)
    async def rate_limit_handler(
        request: Request, exc: RateLimitExceeded
    ) -> JSONResponse:
        retry_after = _retry_after_seconds(request)
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(retry_after)} if retry_after else None,
            content={
                "success": False,
                "data": None,
                "error": {
                    "code": "RATE_LIMITED",
                    "message": "Too many requests. Please wait a moment and try again.",
                    "details": (
                        {"retry_after_seconds": retry_after} if retry_after else None
                    ),
                },
                "request_id": getattr(request.state, "request_id", None),
            },
        )

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        detail = exc.detail
        if isinstance(detail, dict) and "code" in detail:
            error = {
                "code": detail["code"],
                "message": detail.get("message", ""),
                "details": detail.get("details"),
            }
        else:
            error = {"code": "HTTP_ERROR", "message": str(detail), "details": None}
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "success": False,
                "data": None,
                "error": error,
                "request_id": getattr(request.state, "request_id", None),
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        # Pydantic v2 stuffs the original exception instance into each
        # error's ``ctx`` (e.g. the raw ``ValueError`` raised by a
        # ``@field_validator``).  Those instances are not JSON-serializable,
        # so feed the whole list through ``jsonable_encoder`` first.  That
        # coerces unknown objects to their string form, preserving the
        # human-readable error while keeping the response serializable.
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "success": False,
                "data": None,
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "Validation failed",
                    "details": jsonable_encoder(_scrub_pii_inputs(exc.errors())),
                },
                "request_id": getattr(request.state, "request_id", None),
            },
        )

    @app.exception_handler(AccountSuspended)
    async def account_suspended_handler(request: Request, exc: AccountSuspended):
        # One mapping for every sign-in path and the token gate (AML Task 5a).
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={
                "success": False,
                "data": None,
                "error": {
                    "code": ACCOUNT_SUSPENDED_CODE,
                    "message": ACCOUNT_SUSPENDED_MESSAGE,
                    "details": None,
                },
                "request_id": getattr(request.state, "request_id", None),
            },
        )

    @app.exception_handler(Exception)
    async def fallback_handler(request: Request, exc: Exception):
        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "data": None,
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "An unexpected error occurred",
                    "details": None,
                },
                "request_id": getattr(request.state, "request_id", None),
            },
        )
