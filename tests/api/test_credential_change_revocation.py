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


def _change(client, caller, *, old="1234", new="9876", refresh="__own__"):
    if refresh == "__own__":
        refresh = caller["refresh_token"]
    body = {"old_pin": old, "new_pin": new}
    if refresh is not None:
        body["refresh_token"] = refresh
    return client.post("/api/v1/auth/pin/change", json=body, headers=_bearer(caller))


@pytest.mark.asyncio
async def test_pin_change_revokes_everything_and_returns_working_pair(client):
    phone = "+2348077700003"
    caller = await _seed(client, email="revoke3@test.co", phone=phone)
    other = await _login(client, phone)  # second device

    r = await _change(client, caller)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["ok"] is True
    new = data["tokens"]
    assert set(new) == {"access_token", "refresh_token", "expires_in"}

    # New pair works immediately (no waiting): access, step-up with the new
    # PIN, and refresh rotation. Checked before touching the dead sessions
    # because refreshing a revoked jti is handled as a replay.
    assert await _me(client, new) == 200
    v = await client.post("/api/v1/auth/pin/verify", json={"pin": "9876"}, headers=_bearer(new))
    assert v.status_code == 200, v.text
    rotated = await _refresh(client, new)
    assert rotated.status_code == 200, rotated.text

    # Old pair of this device and the other device are dead.
    for dead in (caller, other):
        me = await client.get("/api/v1/auth/me", headers=_bearer(dead))
        assert me.status_code == 401, me.text
        assert me.json()["error"]["code"] == "TOKEN_REVOKED"
    assert (await _refresh(client, caller)).status_code == 401
    assert (await _refresh(client, other)).status_code == 401


@pytest.mark.asyncio
async def test_pin_change_bruteforce_hits_shared_lockout(client):
    caller = await _seed(client, email="revoke5@test.co", phone="+2348077700005")
    for _ in range(5):
        r = await _change(client, caller, old="0000")
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "INVALID_PIN"
    # Locked now: even the CORRECT old PIN is refused, and so are pin/verify
    # and pin-login (one shared counter).
    r = await _change(client, caller, old="1234")
    assert r.json()["error"]["code"] == "PIN_LOCKED"
    v = await client.post("/api/v1/auth/pin/verify", json={"pin": "1234"}, headers=_bearer(caller))
    assert v.json()["error"]["code"] == "PIN_LOCKED"
    # Nothing was revoked by the failures.
    assert await _me(client, caller) == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["empty", "garbage", "access_token", "other_user"])
async def test_pin_change_bad_refresh_token_rejected_and_nothing_revoked(client, variant):
    phone = "+2348077700006"
    caller = await _seed(client, email="revoke6@test.co", phone=phone)
    other_session = await _login(client, phone)
    victim = await _seed(client, email="revoke7@test.co", phone="+2348077700007")
    refresh = {
        "empty": "",
        "garbage": "not-a-jwt",
        "access_token": caller["access_token"],
        "other_user": victim["refresh_token"],
    }[variant]

    r = await _change(client, caller, refresh=refresh)
    assert r.status_code == 401, r.text
    assert r.json()["error"]["code"] == "INVALID_TOKEN"
    # Rejected before any PIN work: a wrong-token request with the right PIN
    # changed nothing, burned no attempts and revoked nobody.
    assert await _me(client, caller) == 200
    assert await _me(client, other_session) == 200
    assert await _me(client, victim) == 200
    ok = await client.post("/api/v1/auth/pin/verify", json={"pin": "1234"}, headers=_bearer(caller))
    assert ok.status_code == 200, ok.text


@pytest.mark.asyncio
async def test_pin_change_revoked_refresh_token_rejected(client):
    caller = await _seed(client, email="revoke8@test.co", phone="+2348077700008")
    first = await _change(client, caller)
    assert first.status_code == 200
    # The pre-change refresh token is no longer live.
    again = await client.post(
        "/api/v1/auth/pin/change",
        json={"old_pin": "9876", "new_pin": "1111", "refresh_token": caller["refresh_token"]},
        headers=_bearer(first.json()["data"]["tokens"]),
    )
    assert again.status_code == 401, again.text
    assert again.json()["error"]["code"] == "INVALID_TOKEN"


@pytest.mark.asyncio
async def test_pin_change_is_rate_limited(client):
    from app.core.limiter import limiter

    caller = await _seed(client, email="revoke9@test.co", phone="+2348077700009")
    limiter.enabled = True
    limiter.reset()
    try:
        codes = [(await _change(client, caller, refresh="bad")).status_code for _ in range(11)]
    finally:
        limiter.reset()
        limiter.enabled = False
    assert codes[:10] == [401] * 10
    assert codes[10] == 429


@pytest.mark.asyncio
async def test_pin_change_stale_rotated_refresh_token_is_side_effect_free(client):
    """The app refreshes on access-token expiry (rotating the refresh token)
    and replays the /pin/change body with the now-stale refresh token. That
    must be a plain 401 INVALID_TOKEN: no replay detection, no revoke_all."""
    phone = "+2348077700010"
    caller = await _seed(client, email="revoke10@test.co", phone=phone)
    other = await _login(client, phone)
    rotated = await _refresh(client, caller)
    assert rotated.status_code == 200, rotated.text
    fresh = rotated.json()["data"]

    stale = await client.post(
        "/api/v1/auth/pin/change",
        json={"old_pin": "1234", "new_pin": "9876", "refresh_token": caller["refresh_token"]},
        headers=_bearer(fresh),
    )
    assert stale.status_code == 401, stale.text
    assert stale.json()["error"]["code"] == "INVALID_TOKEN"
    # Nothing revoked: rotated pair and the other device still work.
    assert await _me(client, fresh) == 200
    assert await _me(client, other) == 200
    assert (await _refresh(client, other)).status_code == 200

    retry = await client.post(
        "/api/v1/auth/pin/change",
        json={"old_pin": "1234", "new_pin": "9876", "refresh_token": fresh["refresh_token"]},
        headers=_bearer(fresh),
    )
    assert retry.status_code == 200, retry.text


@pytest.mark.asyncio
async def test_pin_change_legacy_no_refresh_token_changes_pin_revokes_nothing(client, caplog):
    # TODO(remove with the legacy branch once app >= 1.2.5+8 is the minimum).
    phone = "+2348077700011"
    caller = await _seed(client, email="revoke11@test.co", phone=phone)
    other = await _login(client, phone)
    r = await _change(client, caller, refresh=None)
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {"ok": True}
    # Sessions intact, PIN actually changed.
    assert await _me(client, caller) == 200
    assert await _me(client, other) == 200
    v = await client.post("/api/v1/auth/pin/verify", json={"pin": "9876"}, headers=_bearer(caller))
    assert v.status_code == 200, v.text


@pytest.mark.asyncio
async def test_pin_change_legacy_wrong_pin_counts_toward_lockout(client):
    caller = await _seed(client, email="revoke12@test.co", phone="+2348077700012")
    for _ in range(5):
        r = await _change(client, caller, old="0000", refresh=None)
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "INVALID_PIN"
    r = await _change(client, caller, old="1234", refresh=None)
    assert r.json()["error"]["code"] == "PIN_LOCKED"
    # The lockout is shared: the token-bearing path is locked too.
    r = await _change(client, caller, old="1234")
    assert r.json()["error"]["code"] == "PIN_LOCKED"


@pytest.mark.asyncio
async def test_pin_change_empty_refresh_token_is_not_a_legacy_downgrade(client):
    caller = await _seed(client, email="revoke13@test.co", phone="+2348077700013")
    r = await _change(client, caller, refresh="")
    assert r.status_code == 401, r.text
    assert r.json()["error"]["code"] == "INVALID_TOKEN"
    ok = await client.post("/api/v1/auth/pin/verify", json={"pin": "1234"}, headers=_bearer(caller))
    assert ok.status_code == 200, ok.text  # PIN unchanged
