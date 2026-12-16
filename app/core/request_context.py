"""Per-request facts for AML monitoring (plan Task 6a, N14).

``RequestContextMiddleware`` binds one ``RequestContext`` per HTTP request:
the app's per-install device id (``X-Device-Id``), the client ip (already
resolved through the trusted proxy list by the gunicorn worker), and the app
build and platform. ``get_current_user`` fills in ``user_id`` once the caller
is known, so services deep in a money path can stamp a transaction's facts
without the request being passed down.

The object is mutable on purpose: Starlette and FastAPI copy contextvars into
new tasks and threads, so a value *set* downstream would not be seen upstream,
but a field written on the shared object is.

None of these values is ever used for authentication. They are signals only,
and the device id is a random per-install id with no personal data (N14).
"""

from __future__ import annotations

import ipaddress
import re
from contextvars import ContextVar, Token
from dataclasses import dataclass
from uuid import UUID

DEVICE_ID_MAX = 64
IP_MAX = 45
# Postgres int4: a larger client-chosen build would fail the insert it rides on.
BUILD_MAX = 2**31 - 1
# URL-safe alphabet: the app's ids carry "_", and the biometric schema
# (app/schemas/biometric.py) accepts the same id with "_".
_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


@dataclass
class RequestContext:
    device_id: str | None = None
    ip_address: str | None = None
    app_build: int | None = None
    app_platform: str | None = None
    user_id: UUID | None = None


_current: ContextVar[RequestContext | None] = ContextVar("request_context", default=None)


def current() -> RequestContext | None:
    return _current.get()


def bind(ctx: RequestContext | None) -> Token:
    return _current.set(ctx)


def reset(token: Token) -> None:
    _current.reset(token)


def set_user(user_id: UUID) -> None:
    ctx = _current.get()
    if ctx is not None:
        ctx.user_id = user_id


def clean_device_id(raw: str | None) -> str | None:
    """Accept a plain URL-safe id (letters, digits, "-", "_"); anything else is dropped."""
    if not raw:
        return None
    value = raw.strip()
    return value if _DEVICE_ID_RE.fullmatch(value) else None


def clean_ip(raw: str | None) -> str | None:
    """Canonical form (IPv4-mapped IPv6 as IPv4), so the admin filter matches."""
    if not raw:
        return None
    try:
        ip = ipaddress.ip_address(str(raw).strip())
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return str(ip)[:IP_MAX]


def clean_build(build: int | None) -> int | None:
    return build if isinstance(build, int) and 0 <= build <= BUILD_MAX else None


def for_owner(user_id: UUID | None) -> RequestContext | None:
    """The request's context only when the signed-in caller IS ``user_id``.

    A transaction row for someone else (the recipient of a P2P, created inside
    the sender's request) must never carry the sender's device or ip."""
    ctx = _current.get()
    if ctx is None or ctx.user_id is None or user_id is None:
        return None
    return ctx if str(ctx.user_id) == str(user_id) else None
