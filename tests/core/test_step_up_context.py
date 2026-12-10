"""``X-Step-Up-Token`` reaches the transaction gate on every route (N18): one
middleware sets it for the request, so no money endpoint can forget it."""

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.step_up_context import current_step_up_token
from app.middleware.step_up_token import StepUpTokenMiddleware


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(StepUpTokenMiddleware)

    @app.get("/async")
    async def a():
        return {"token": current_step_up_token.get()}

    @app.get("/sync")
    def s():
        return {"token": current_step_up_token.get()}

    return app


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/async", "/sync"])
async def test_header_is_visible_to_async_and_sync_routes(path):
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.get(path, headers={"X-Step-Up-Token": "tok-1"})
        assert r.json() == {"token": "tok-1"}
        r = await c.get(path)
        assert r.json() == {"token": None}
    assert current_step_up_token.get() is None


@pytest.mark.asyncio
async def test_oversized_header_is_ignored():
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as c:
        r = await c.get("/async", headers={"X-Step-Up-Token": "x" * 600})
    assert r.json() == {"token": None}


def test_the_app_installs_the_middleware():
    from app.main import app

    assert any(m.cls is StepUpTokenMiddleware for m in app.user_middleware)
