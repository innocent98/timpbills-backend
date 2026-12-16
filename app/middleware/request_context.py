"""Binds the AML request context (device id, client ip, app build) for every
HTTP request. Pure ASGI so the contextvar is set in the task that runs the
route; see app/core/request_context.py."""

from __future__ import annotations

from app.core import request_context
from app.services.app_version_gate import MIN_BUILD_KEYS, parse_build


def _header(scope, name: bytes) -> str | None:
    for key, value in scope.get("headers") or ():
        if key.lower() == name:
            try:
                return value.decode("latin-1")
            except Exception:  # noqa: BLE001 - a bad header is just absent
                return None
    return None


def context_from_scope(scope) -> request_context.RequestContext:
    client = scope.get("client")
    platform = (_header(scope, b"x-app-platform") or "").strip().lower()
    return request_context.RequestContext(
        device_id=request_context.clean_device_id(_header(scope, b"x-device-id")),
        ip_address=request_context.clean_ip(client[0] if client else None),
        app_build=request_context.clean_build(parse_build(_header(scope, b"x-app-version"))),
        app_platform=platform if platform in MIN_BUILD_KEYS else None,
    )


class RequestContextMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        token = request_context.bind(context_from_scope(scope))
        try:
            await self.app(scope, receive, send)
        finally:
            request_context.reset(token)
