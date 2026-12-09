"""Mask customer contact details in every admin API response, by permission.

Only roles with ``users.view`` may see a customer's email or phone. Other
permissions (``tx.view``, ``anchor.view``, ``reports.view``, ``approvals.view``)
are broader than that, so any payload they unlock is masked here, centrally,
instead of route by route: a new field or a new endpoint cannot forget it.

Rules:
- Applies to JSON responses under ``{API_V1_STR}/admin``.
- The caller's role is recorded by ``require_admin`` in ``request.state``. If no
  role was recorded (sign-in routes, or a route that skipped ``require_admin``)
  the response is masked: fail closed.
- Any key whose name contains ``email`` or ``phone`` (any case, any nesting, in
  lists too) is set to ``null``, unless its value is a boolean (``email_verified``
  is a fact, not a contact detail). Keys stay, so the response shape never changes.
- Subtrees under ``ADMIN_IDENTITY_KEYS`` describe admins (the signed-in admin,
  an audit actor, an approval's requester or decider) and are left as is.
"""

from __future__ import annotations

import json
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import settings
from app.services.admin_permissions import has_permission

CONTACT_MARKERS = ("email", "phone")
ADMIN_IDENTITY_KEYS = frozenset({"admin", "actor", "requested_by", "decided_by"})
STATE_ROLE_KEY = "admin_role"


def is_contact_key(key: str) -> bool:
    k = key.lower()
    return any(m in k for m in CONTACT_MARKERS)


def mask_contacts(data: Any) -> Any:
    """Return ``data`` with every contact-shaped value set to None."""
    if isinstance(data, dict):
        out = {}
        for k, v in data.items():
            if isinstance(k, str) and k in ADMIN_IDENTITY_KEYS:
                out[k] = v
            elif isinstance(k, str) and is_contact_key(k) and not isinstance(v, bool):
                out[k] = None
            else:
                out[k] = mask_contacts(v)
        return out
    if isinstance(data, list):
        return [mask_contacts(v) for v in data]
    return data


def caller_sees_contacts(scope: Scope) -> bool:
    role = (scope.get("state") or {}).get(STATE_ROLE_KEY)
    return role is not None and has_permission(role, "users.view")


class AdminContactMaskMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.prefix = f"{settings.API_V1_STR}/admin"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope.get("path", "").startswith(self.prefix):
            await self.app(scope, receive, send)
            return

        start: Message | None = None
        buffering = False
        chunks: list[bytes] = []

        async def _send(message: Message) -> None:
            nonlocal start, buffering
            if message["type"] == "http.response.start":
                # The endpoint has run, so require_admin has recorded the role.
                buffering = _is_json(message) and not caller_sees_contacts(scope)
                if not buffering:
                    await send(message)
                else:
                    start = message
                return
            if not buffering or message["type"] != "http.response.body":
                await send(message)
                return
            chunks.append(message.get("body", b""))
            if message.get("more_body", False):
                return
            body = _mask_body(b"".join(chunks))
            headers = [
                (k, v) for k, v in (start or {}).get("headers", [])
                if k.lower() != b"content-length"
            ]
            headers.append((b"content-length", str(len(body)).encode()))
            await send({**(start or {}), "headers": headers})
            await send({"type": "http.response.body", "body": body, "more_body": False})

        await self.app(scope, receive, _send)


def _is_json(start: Message) -> bool:
    for k, v in start.get("headers", []):
        if k.lower() == b"content-type":
            return b"json" in v.lower()
    return False


def _mask_body(body: bytes) -> bytes:
    if not body:
        return body
    try:
        payload = json.loads(body)
    except ValueError:
        return body
    # Same encoding as Starlette's JSONResponse.
    return json.dumps(
        mask_contacts(payload), ensure_ascii=False, allow_nan=False, separators=(",", ":"),
    ).encode("utf-8")
