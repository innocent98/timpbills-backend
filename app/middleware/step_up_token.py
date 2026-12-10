"""Pure ASGI middleware: put ``X-Step-Up-Token`` in a context variable for the
duration of the request (see ``app.core.step_up_context``). Pure ASGI rather
than ``BaseHTTPMiddleware`` so the value is set in the same context the route
runs in (sync routes get a copy in the threadpool)."""

from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.step_up_context import MAX_TOKEN_LENGTH, current_step_up_token

_HEADER = b"x-step-up-token"


class StepUpTokenMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        value = None
        for name, raw in scope.get("headers") or ():
            if name == _HEADER:
                text = raw.decode("latin-1").strip()
                value = text if 0 < len(text) <= MAX_TOKEN_LENGTH else None
                break
        token = current_step_up_token.set(value)
        try:
            await self.app(scope, receive, send)
        finally:
            current_step_up_token.reset(token)
