from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport

from app.main import app
from app.api.deps import (
    get_db,
    get_redis,
    get_token_store,
    get_email_provider,
    reset_fake_sms,
    reset_fake_email,
    reset_fake_paystack,
)
from app.integrations.email.fake import FakeEmailClient
from app.core.limiter import limiter
from fakeredis.aioredis import FakeRedis
from app.services.token_store import RedisTokenStore

import tests.e2e.test_auth_full_flows as _e2e_mod
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

_test_email_client = FakeEmailClient()


@pytest_asyncio.fixture
async def client(db_session):
    def _get_db():
        try:
            yield db_session
        finally:
            pass

    fake_redis = FakeRedis(decode_responses=True)

    def _get_token_store():
        return RedisTokenStore(redis=fake_redis)

    def _get_email():
        return _test_email_client

    async def _get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = _get_token_store
    app.dependency_overrides[get_email_provider] = _get_email
    app.dependency_overrides[get_redis] = _get_redis
    reset_fake_sms()
    reset_fake_email()
    reset_fake_paystack()
    _test_email_client.sent.clear()

    # Patch the e2e module's email client so _seed_logged_in_user reads our emails
    _orig = _e2e_mod._e2e_email_client
    _e2e_mod._e2e_email_client = _test_email_client

    limiter.enabled = False
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    limiter.enabled = True

    _e2e_mod._e2e_email_client = _orig
    await fake_redis.aclose()
    app.dependency_overrides.clear()


async def _pin_token(client, headers) -> str:
    r = await client.post("/api/v1/auth/pin/verify", json={"pin": "8527"}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["data"]["pin_token"]


def _assert_invalid_token(r):
    assert r.status_code == 401, r.text
    assert r.json()["error"]["code"] == "INVALID_TOKEN"


@pytest.mark.asyncio
async def test_pin_token_as_bearer_rejected_on_me(client):
    """The money-ops pin_token is an X-Pin-Token credential, never a session."""
    _, headers = await _seed_logged_in_user(client)
    pin_token = await _pin_token(client, headers)
    r = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {pin_token}"})
    _assert_invalid_token(r)


@pytest.mark.asyncio
async def test_pin_token_as_bearer_rejected_on_logout(client):
    _, headers = await _seed_logged_in_user(client)
    pin_token = await _pin_token(client, headers)
    r = await client.post(
        "/api/v1/auth/logout",
        json={},
        headers={"Authorization": f"Bearer {pin_token}"},
    )
    _assert_invalid_token(r)


@pytest.mark.asyncio
async def test_pin_token_as_bearer_and_pin_header_rejected_on_money_route(client):
    """Bearer = pin_token + X-Pin-Token = same pin_token: the pre-fix bypass
    that let a stolen pin_token alone authorise a money write."""
    _, headers = await _seed_logged_in_user(client)
    pin_token = await _pin_token(client, headers)
    r = await client.post(
        "/api/v1/wallet/fund",
        json={"amount": "5000.00"},
        headers={
            "Authorization": f"Bearer {pin_token}",
            "X-Pin-Token": pin_token,
            "Idempotency-Key": str(uuid4()),
        },
    )
    _assert_invalid_token(r)


@pytest.mark.asyncio
async def test_pin_setup_scoped_token_as_bearer_rejected(client):
    from app.core.security import create_pin_setup_token, decode_token

    tokens, _ = await _seed_logged_in_user(client)
    scoped = create_pin_setup_token(user_id=decode_token(tokens["access_token"])["sub"])
    r = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {scoped}"})
    _assert_invalid_token(r)


@pytest.mark.asyncio
async def test_normal_access_token_still_works_as_bearer(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get("/api/v1/auth/me", headers=headers)
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_pin_token_still_works_as_x_pin_token(client):
    _, headers = await _seed_logged_in_user(client)
    pin_token = await _pin_token(client, headers)
    r = await client.post(
        "/api/v1/wallet/fund",
        json={"amount": "5000.00"},
        headers={**headers, "X-Pin-Token": pin_token, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 200, r.text
