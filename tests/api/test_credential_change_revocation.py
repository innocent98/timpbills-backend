"""Credential changes revoke sessions.

* /auth/password/reset stamps tokens_revoked_at and clears refresh + grace keys
  (account-recovery path: whoever held the old password loses every session).
* /auth/pin/change revokes every OTHER session but keeps the caller signed in
  by returning a fresh token pair in the response.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

from app.api.deps import (
    get_db,
    get_email_provider,
    get_redis,
    get_token_store,
    reset_fake_email,
    reset_fake_sms,
)
from app.core.limiter import limiter
from app.integrations.email.fake import FakeEmailClient
from app.main import app
from app.services.token_store import RedisTokenStore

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

    def _get_redis():
        return fake_redis

    def _get_email():
        return _test_email_client

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = _get_token_store
    app.dependency_overrides[get_redis] = _get_redis
    app.dependency_overrides[get_email_provider] = _get_email
    reset_fake_sms()
    reset_fake_email()
    _test_email_client.sent.clear()

    limiter.enabled = False
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    limiter.enabled = True
    await fake_redis.aclose()
    app.dependency_overrides.clear()


PHONE = "+2348077700001"
EMAIL = "revoke1@test.co"


async def _seed(client: AsyncClient, *, email: str, phone: str, pin: str = "1234") -> dict:
    r = await client.post(
        "/api/v1/auth/register",
        json={"full_name": "Revoke User", "phone": phone, "email": email, "password": "Secret1!"},
    )
    assert r.status_code == 201, r.text
    from tests._b9_seed import stamp_for_email_verify_tokens

    stamp_for_email_verify_tokens(email=email, pin=pin)
    code = _test_email_client.sent[-1].code_or_body
    r2 = await client.post("/api/v1/auth/email/verify", json={"email": email, "code": code})
    assert r2.status_code == 200, r2.text
    return r2.json()["data"]["tokens"]


async def _login(client: AsyncClient, phone: str, password: str = "Secret1!") -> dict:
    r = await client.post("/api/v1/auth/login", json={"phone": phone, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["data"]["tokens"]


def _bearer(tokens: dict) -> dict:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


async def _me(client, tokens) -> int:
    return (await client.get("/api/v1/auth/me", headers=_bearer(tokens))).status_code


async def _refresh(client, tokens):
    return await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )


# ---- reset_password ---------------------------------------------------------


@pytest.mark.asyncio
async def test_password_reset_revokes_all_sessions(client):
    tokens = await _seed(client, email=EMAIL, phone=PHONE)
    assert await _me(client, tokens) == 200

    from app.integrations.termii import factory as termii_factory

    sms = termii_factory.get_fake_singleton()
    sms.sent.clear()
    r = await client.post("/api/v1/auth/password/forgot", json={"identifier": PHONE})
    assert r.status_code == 200, r.text
    code = sms.sent[-1].code_or_message
    r = await client.post(
        "/api/v1/auth/password/reset",
        json={"identifier": PHONE, "code": code, "new_password": "Newpass2!"},
    )
    assert r.status_code == 200, r.text

    me = await client.get("/api/v1/auth/me", headers=_bearer(tokens))
    assert me.status_code == 401, me.text
    assert me.json()["error"]["code"] == "TOKEN_REVOKED"
    assert (await _refresh(client, tokens)).status_code == 401


@pytest.mark.asyncio
async def test_password_reset_clears_refresh_grace_entries(client, db_session):
    """A rotated-out refresh token must not be answerable from the grace cache
    after a reset (revoke_all drops refresh_grace:* keys)."""
    import asyncio

    tokens = await _seed(client, email="revoke2@test.co", phone="+2348077700002")
    rotated = await _refresh(client, tokens)
    assert rotated.status_code == 200, rotated.text

    from app.integrations.termii import factory as termii_factory

    sms = termii_factory.get_fake_singleton()
    sms.sent.clear()
    await client.post("/api/v1/auth/password/forgot", json={"identifier": "+2348077700002"})
    code = sms.sent[-1].code_or_message
    r = await client.post(
        "/api/v1/auth/password/reset",
        json={"identifier": "+2348077700002", "code": code, "new_password": "Newpass2!"},
    )
    assert r.status_code == 200, r.text

    # Replaying the OLD refresh inside the grace window would normally get the
    # cached pair back; after a reset it must be refused.
    assert (await _refresh(client, tokens)).status_code == 401
    # Let the reset second pass so a fresh login is not caught by `<=`.
    await asyncio.sleep(1.1)
    fresh = await _login(client, "+2348077700002", "Newpass2!")
    assert await _me(client, fresh) == 200


# ---- change_pin -------------------------------------------------------------


@pytest.mark.asyncio
async def test_pin_change_revokes_other_sessions_and_keeps_caller(client):
    phone = "+2348077700003"
    caller = await _seed(client, email="revoke3@test.co", phone=phone)
    other = await _login(client, phone)  # second device
    assert await _me(client, other) == 200

    r = await client.post(
        "/api/v1/auth/pin/change",
        json={"old_pin": "1234", "new_pin": "9876"},
        headers=_bearer(caller),
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["ok"] is True
    new = data["tokens"]
    assert set(new) == {"access_token", "refresh_token", "expires_in"}

    # The caller continues on the pair returned by the change. Checked BEFORE
    # the other device's refresh attempt: refreshing a revoked jti is treated
    # as a replay and (pre-existing behaviour) revokes every session.
    assert await _me(client, new) == 200
    rotated = await _refresh(client, new)
    assert rotated.status_code == 200, rotated.text

    # The other device is signed out everywhere it could come back from.
    other_me = await client.get("/api/v1/auth/me", headers=_bearer(other))
    assert other_me.status_code == 401, other_me.text
    assert other_me.json()["error"]["code"] == "TOKEN_REVOKED"
    assert (await _refresh(client, other)).status_code == 401

    # And the new PIN works for step-up.
    v = await client.post(
        "/api/v1/auth/pin/verify", json={"pin": "9876"}, headers=_bearer(rotated.json()["data"])
    )
    assert v.status_code == 200, v.text


@pytest.mark.asyncio
async def test_pin_change_failure_does_not_revoke_anything(client):
    phone = "+2348077700004"
    caller = await _seed(client, email="revoke4@test.co", phone=phone)
    other = await _login(client, phone)

    r = await client.post(
        "/api/v1/auth/pin/change",
        json={"old_pin": "0000", "new_pin": "9876"},
        headers=_bearer(caller),
    )
    assert r.status_code == 401, r.text
    assert await _me(client, caller) == 200
    assert await _me(client, other) == 200
    assert (await _refresh(client, other)).status_code == 200
