"""Mask customer contact details in every admin API response, by permission.

Only roles with ``users.view`` may see a customer's email or phone. Other
permissions (``tx.view``, ``anchor.view``, ``reports.view``, ``approvals.view``)
are broader than that, so any payload they unlock is masked here, centrally,
instead of route by route: a new field or a new endpoint cannot forget it.

Rules:
- Applies to every response under ``{API_V1_STR}/admin`` (``root_path`` ignored).
  For a caller who may not see contacts, a JSON body is masked, an empty body
  passes, and any other body (CSV, text, unparseable JSON) is refused with 403
  ``RESPONSE_NOT_MASKABLE``: an export must mask its own columns and opt out
  explicitly (``request.state.admin_response_self_masked = True``, the
  transaction CSV of AML Task 6a) rather than leak by default.
- The caller's role is recorded by ``require_admin`` in ``request.state``. If no
  role was recorded (sign-in routes, or a route that skipped ``require_admin``)
  the response is masked: fail closed.
- Any key whose name contains ``email`` or ``phone`` (any case, any nesting, in
  lists too) is set to ``null``, unless its value is a boolean (``email_verified``
  is a fact, not a contact detail). Keys stay, so the response shape never changes.
- Subtrees under ``ADMIN_IDENTITY_KEYS`` describe admins (the signed-in admin,
  an audit actor, an approval's requester or decider) and are left as is, but
  only near the top of the body (``data.X``, ``data.items[].X``,
  ``data.approval.X``): deeper, server-built blobs such as audit ``before`` /
  ``after`` or event ``context`` are masked like everything else.
- ``ADMIN_EMAIL_KEYS`` name leaf keys that hold an admin's own email
  (``actor_admin_email`` in transaction event context) and are kept.
"""

from __future__ import annotations

import json
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import settings
from app.services.admin_permissions import has_permission

CONTACT_MARKERS = ("email", "phone")
ADMIN_IDENTITY_KEYS = frozenset({"admin", "actor", "requested_by", "decided_by"})
ADMIN_EMAIL_KEYS = frozenset({"actor_admin_email", "actor_email"})
# The envelope is depth 0 and ``data`` depth 1, so identities may sit in a dict at
# depth 1 (``data``) or 2 (``data.items[]``, ``data.approval``).
_IDENTITY_MAX_DEPTH = 2
STATE_ROLE_KEY = "admin_role"
# Set by a route whose non-JSON body (a CSV export) was built without any
# contact column; the middleware then passes it through for every role. Server
# side only (request.state), never from the client.
STATE_SELF_MASKED_KEY = "admin_response_self_masked"


def is_contact_key(key: str) -> bool:
    k = key.lower()
    return any(m in k for m in CONTACT_MARKERS)


def mask_contacts(data: Any, _depth: int = 0) -> Any:
    """Return ``data`` with every contact-shaped value set to None."""
    if isinstance(data, dict):
        out = {}
        for k, v in data.items():
            key = k if isinstance(k, str) else ""
            if key in ADMIN_IDENTITY_KEYS and _depth <= _IDENTITY_MAX_DEPTH:
                out[k] = v
            elif key in ADMIN_EMAIL_KEYS:
                out[k] = v
            elif is_contact_key(key) and not isinstance(v, bool):
                out[k] = None
            else:
                out[k] = mask_contacts(v, _depth + 1)
        return out
    if isinstance(data, list):
        return [mask_contacts(v, _depth) for v in data]
    return data


def caller_sees_contacts(scope: Scope) -> bool:
    role = (scope.get("state") or {}).get(STATE_ROLE_KEY)
    return role is not None and has_permission(role, "users.view")


def _self_masked(scope: Scope) -> bool:
    return (scope.get("state") or {}).get(STATE_SELF_MASKED_KEY) is True


class AdminContactMaskMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.prefix = f"{settings.API_V1_STR}/admin"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _route_path(scope).startswith(self.prefix):
            await self.app(scope, receive, send)
            return

        start: Message | None = None
        buffering = False
        chunks: list[bytes] = []

        async def _send(message: Message) -> None:
            nonlocal start, buffering
            if message["type"] == "http.response.start":
                # The endpoint has run, so require_admin has recorded the role.
                buffering = not caller_sees_contacts(scope) and not _self_masked(scope)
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
            body, start = _masked(start or {}, b"".join(chunks))
            headers = [
                (k, v) for k, v in (start or {}).get("headers", [])
                if k.lower() != b"content-length"
            ]
            headers.append((b"content-length", str(len(body)).encode()))
            await send({**(start or {}), "headers": headers})
            await send({"type": "http.response.body", "body": body, "more_body": False})

        await self.app(scope, receive, _send)


def _route_path(scope: Scope) -> str:
    path = scope.get("path", "")
    root = scope.get("root_path", "")
    if root and path.startswith(root):
        path = path[len(root):]
    return path


def _is_json(start: Message) -> bool:
    for k, v in start.get("headers", []):
        if k.lower() == b"content-type":
            return b"json" in v.lower()
    return False


_NOT_MASKABLE = json.dumps({
    "success": False, "data": None,
    "error": {"code": "RESPONSE_NOT_MASKABLE",
              "message": "This response cannot be shown to your role.", "details": None},
    "request_id": None,
}, separators=(",", ":")).encode()


def _masked(start: Message, body: bytes) -> tuple[bytes, Message]:
    """The body to send to a caller who may not see contacts, and its start message."""
    if not body:
        return body, start
    if _is_json(start):
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None
        else:
            # Same encoding as Starlette's JSONResponse.
            return json.dumps(
                mask_contacts(payload), ensure_ascii=False, allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8"), start
    headers = [(k, v) for k, v in start.get("headers", []) if k.lower() != b"content-type"]
    headers.append((b"content-type", b"application/json"))
    return _NOT_MASKABLE, {**start, "status": 403, "headers": headers}
