"""Refuse oversized uploads before the body is spooled (Task B3 review point 7).

Starlette writes a whole multipart body to disk before auth, the rate limiter
or the route's own size check run. This pure ASGI middleware answers 413 on a
``Content-Length`` above the cap, and for a body without one (chunked) counts
the bytes as they arrive and stops the request once the cap is passed.
"""

from __future__ import annotations

import json
import re
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.db.models.aml_case import ATTACHMENT_MAX_BYTES
from app.db.models.business_document import MAX_DOCUMENT_BYTES

# Multipart framing and the form fields around the file.
_OVERHEAD = 1024 * 1024
# (path, byte cap, error code, message)
LIMITS: tuple[tuple[re.Pattern[str], int, str, str], ...] = (
    (
        re.compile(r"^/api/v1/businesses/[^/]+/documents/?$"),
        MAX_DOCUMENT_BYTES + _OVERHEAD,
        "DOCUMENT_TOO_LARGE",
        "The file is larger than 10 MB.",
    ),
    (
        re.compile(r"^/api/v1/admin/aml/cases/[^/]+/attachments/?$"),
        ATTACHMENT_MAX_BYTES + _OVERHEAD,
        "ATTACHMENT_TOO_LARGE",
        "The file is larger than 5 MB.",
    ),
)


def _rule_for(path: str) -> tuple[int, str, str] | None:
    """(byte cap, error code, message) for an upload route, else None."""
    for pattern, limit, code, message in LIMITS:
        if pattern.match(path):
            return limit, code, message
    return None


def _limit_for(path: str) -> int | None:
    rule = _rule_for(path)
    return rule[0] if rule else None


async def _send_413(send: Send, code: str, message: str) -> None:
    body = json.dumps(
        {
            "success": False,
            "data": None,
            "error": {
                "code": code,
                "message": message,
                "details": None,
            },
            "request_id": None,
        }
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") not in ("POST", "PUT", "PATCH"):
            return await self.app(scope, receive, send)
        found = _rule_for(scope.get("path", ""))
        if found is None:
            return await self.app(scope, receive, send)
        limit, code, message_text = found
        length = dict(scope.get("headers") or []).get(b"content-length")
        if length is not None:
            if not length.isdigit() or int(length) > limit:
                return await _send_413(send, code, message_text)
            return await self.app(scope, receive, send)

        state: dict[str, Any] = {"received": 0, "over": False, "started": False}

        async def limited_receive() -> Message:
            if state["over"]:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                state["received"] += len(message.get("body", b""))
                if state["received"] > limit:
                    state["over"] = True
                    if not state["started"]:
                        state["started"] = True
                        await _send_413(send, code, message_text)
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: Message) -> None:
            if state["over"]:
                return  # the 413 has been sent; drop whatever the app answers
            if message["type"] == "http.response.start":
                state["started"] = True
            await send(message)

        await self.app(scope, limited_receive, guarded_send)
