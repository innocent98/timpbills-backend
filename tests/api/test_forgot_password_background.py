"""POST /auth/password/forgot answers before any lookup, hash or send runs, so
response time cannot tell a registered identifier from an unknown one."""

import pytest
from fastapi import BackgroundTasks

from app.api.v1.endpoints.auth import forgot_password
from app.schemas.auth import ForgotPasswordRequest


class _FakeRequest:
    class state:  # noqa: N801
        request_id = "req-1"


class _Svc:
    def __init__(self, exc: Exception | None = None):
        self.calls: list[str] = []
        self.exc = exc

    async def forgot_password(self, identifier: str) -> None:
        self.calls.append(identifier)
        if self.exc:
            raise self.exc


async def _call(svc, bg):
    # The slowapi decorator wraps the handler; call the undecorated function.
    handler = getattr(forgot_password, "__wrapped__", forgot_password)
    return await handler(_FakeRequest(), ForgotPasswordRequest(identifier="08011112222"), bg, svc)


@pytest.mark.asyncio
async def test_handler_defers_all_work_to_a_background_task():
    svc, bg = _Svc(), BackgroundTasks()
    out = await _call(svc, bg)
    assert svc.calls == []  # nothing ran on the request path
    assert len(bg.tasks) == 1
    assert out["success"] is True  # the same envelope for every identifier
    await bg()
    assert svc.calls == ["08011112222"]


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [ValueError("x"), RuntimeError("termii down")])
async def test_background_failure_is_logged_not_raised(exc):
    svc, bg = _Svc(exc), BackgroundTasks()
    await _call(svc, bg)
    await bg()  # must not raise: there is no client left to tell
    assert svc.calls == ["08011112222"]
