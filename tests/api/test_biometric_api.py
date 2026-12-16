"""Biometric endpoints under /auth/biometric (enroll, unlock, verify, revoke, kill switch)."""
from datetime import timedelta
from uuid import uuid4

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
from app.core.config import settings
from app.core.limiter import limiter
from app.core.security import (
    create_access_token,
    create_refresh_token,
    hash_password,
    hash_pin,
)
from app.db.models.user import KycLevel, User
from app.integrations.email.fake import FakeEmailClient
from app.main import app
from app.services.biometric_crypto import build_message
from app.services.token_store import RedisTokenStore
from tests.biometric_helpers import FakeDeviceKey

_test_email_client = FakeEmailClient()


@pytest_asyncio.fixture
async def client(db_session):
    """Async client wired to in-memory SQLite + fakeredis; shares the same
    fake_redis instance across the token_store + pin_service so the test
    can pre-seed lockout keys directly via the redis dependency."""

    def _get_db():
        try:
            yield db_session
        finally:
            pass

    fake_redis = FakeRedis(decode_responses=True)

    def _get_token_store():
        return RedisTokenStore(redis=fake_redis)

    async def _get_redis():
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
        c._fake_redis = fake_redis  # type: ignore[attr-defined]
        yield c
    limiter.enabled = True
    await fake_redis.aclose()
    app.dependency_overrides.clear()


DEV = "dev_aaaaaaaaaaaaaaaa"
PIN = "1357"
B = "/api/v1/auth/biometric"


async def _seed(db_session, client):
    user = User(
        phone="+2348022222222",
        email="bio-api@example.com",
        full_name="Bio Api",
        password_hash=hash_password("Secret1!"),
        referral_code=f"BA{uuid4().hex[:5].upper()}",
        kyc_level=KycLevel.tier_1,
        email_verified=True,
        is_phone_verified=True,
        pin_hash=hash_pin(PIN),
        is_active=True,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    jti = uuid4().hex
    refresh = create_refresh_token(
        subject=str(user.id), jti=jti, expires_in=timedelta(days=30),
    )
    store = RedisTokenStore(redis=client._fake_redis)
    await store.save(user_id=str(user.id), jti=jti, ttl_seconds=30 * 86400)
    access = create_access_token(subject=str(user.id))
    return user, {"Authorization": f"Bearer {access}"}, refresh


def _sig(key, purpose, nonce, user, device=DEV):
    return key.sign(build_message(
        purpose=purpose, nonce=nonce, user_id=str(user.id), device_id=device))


async def _challenge(client, headers, purpose, device=DEV):
    r = await client.post(f"{B}/challenge", headers=headers,
                          json={"purpose": purpose, "device_id": device})
    assert r.status_code == 200, r.text
    return r.json()["data"]["nonce"]


async def _enroll(client, user, headers, key, pin=PIN, device=DEV, public_key=None,
                  signature=None):
    nonce = await _challenge(client, headers, "enroll", device)
    return await client.post(f"{B}/enroll", headers=headers, json={
        "device_id": device,
        "public_key": public_key or key.public_b64,
        "platform": "ios",
        "biometric_type": "face_id",
        "pin": pin,
        "nonce": nonce,
        "signature": signature or _sig(key, "enroll", nonce, user, device),
    })


async def _unlock_body(client, user, refresh, key, signature=None):
    r = await client.post(f"{B}/unlock/challenge",
                          json={"device_id": DEV, "refresh_token": refresh})
    assert r.status_code == 200, r.text
    nonce = r.json()["data"]["nonce"]
    return {
        "refresh_token": refresh, "device_id": DEV, "nonce": nonce,
        "signature": signature or _sig(key, "unlock", nonce, user),
    }


async def _verify_body(client, user, headers, key):
    nonce = await _challenge(client, headers, "pay")
    return {"device_id": DEV, "nonce": nonce, "signature": _sig(key, "pay", nonce, user)}


@pytest.mark.asyncio
async def test_enroll_happy_path_and_me(client, db_session):
    user, h, _ = await _seed(db_session, client)
    r = await _enroll(client, user, h, FakeDeviceKey())
    assert r.status_code == 200, r.text
    assert r.json()["data"]["enabled"] is True
    me = (await client.get("/api/v1/auth/me", headers=h)).json()["data"]
    assert me["biometric_enabled"] is True
    assert me["biometric_device_id"] == DEV
    assert me["biometric_available"] is True


@pytest.mark.asyncio
async def test_me_without_enrolment(client, db_session):
    _, h, _ = await _seed(db_session, client)
    me = (await client.get("/api/v1/auth/me", headers=h)).json()["data"]
    assert me["biometric_enabled"] is False
    assert me["biometric_device_id"] is None


@pytest.mark.asyncio
async def test_unlock_happy_path(client, db_session):
    user, h, refresh = await _seed(db_session, client)
    key = FakeDeviceKey()
    assert (await _enroll(client, user, h, key)).status_code == 200
    body = await _unlock_body(client, user, refresh, key)
    r = await client.post(f"{B}/unlock", json=body)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["tokens"]["access_token"] and data["tokens"]["refresh_token"]
    assert data["pin_set"] is True


@pytest.mark.asyncio
async def test_verify_happy_path_pin_token_accepted(client, db_session):
    user, h, _ = await _seed(db_session, client)
    key = FakeDeviceKey()
    assert (await _enroll(client, user, h, key)).status_code == 200
    r = await client.post(f"{B}/verify", headers=h,
                          json=await _verify_body(client, user, h, key))
    assert r.status_code == 200, r.text
    token = r.json()["data"]["pin_token"]
    assert r.json()["data"]["expires_in"] == 300
    # Below-minimum amount: passes the pin-token guard, fails on business rule.
    g = await client.post(
        "/api/v1/wallet/fund",
        headers={**h, "X-Pin-Token": token, "Idempotency-Key": uuid4().hex},
        json={"amount": "1"},
    )
    assert g.status_code not in (401, 403), g.text


@pytest.mark.asyncio
async def test_kill_switch_all_routes_503(client, db_session, monkeypatch):
    user, h, refresh = await _seed(db_session, client)
    monkeypatch.setattr(settings, "AUTH_BIOMETRIC_ENABLED", False)
    sig = {"nonce": "n", "signature": "s"}
    calls = [
        client.post(f"{B}/challenge", headers=h, json={"purpose": "pay", "device_id": DEV}),
        client.post(f"{B}/unlock/challenge", json={"device_id": DEV, "refresh_token": refresh}),
        client.post(f"{B}/enroll", headers=h, json={
            "device_id": DEV, "public_key": "k", "platform": "ios",
            "biometric_type": "face_id", "pin": PIN, **sig}),
        client.post(f"{B}/unlock", json={"refresh_token": refresh, "device_id": DEV, **sig}),
        client.post(f"{B}/verify", headers=h, json={"device_id": DEV, **sig}),
        client.delete(B, headers=h),
    ]
    for coro in calls:
        r = await coro
        assert r.status_code == 503, r.text
        assert r.json()["error"]["code"] == "BIOMETRIC_DISABLED"
    me = (await client.get("/api/v1/auth/me", headers=h)).json()["data"]
    assert me["biometric_available"] is False


@pytest.mark.asyncio
async def test_malformed_signature_401(client, db_session):
    user, h, _ = await _seed(db_session, client)
    r = await _enroll(client, user, h, FakeDeviceKey(), signature="!!")
    assert r.status_code == 401, r.text
    assert r.json()["error"]["code"] == "BIOMETRIC_INVALID_SIGNATURE"


@pytest.mark.asyncio
async def test_p384_key_at_enroll_401(client, db_session):
    from cryptography.hazmat.primitives.asymmetric import ec
    user, h, _ = await _seed(db_session, client)
    key = FakeDeviceKey(ec.SECP384R1())
    r = await _enroll(client, user, h, key)
    assert r.status_code == 401, r.text
    assert r.json()["error"]["code"] == "BIOMETRIC_INVALID_SIGNATURE"


@pytest.mark.asyncio
async def test_garbage_public_key_401(client, db_session):
    user, h, _ = await _seed(db_session, client)
    r = await _enroll(client, user, h, FakeDeviceKey(), public_key="AAAA")
    assert r.status_code == 401, r.text
    assert r.json()["error"]["code"] == "BIOMETRIC_INVALID_SIGNATURE"


@pytest.mark.asyncio
async def test_bad_device_ids_and_purposes_422(client, db_session):
    user, h, refresh = await _seed(db_session, client)
    for bad in ("short", "dev|aaaaaaaaaaaaaaaaaaaa", "x" * 65):
        r = await client.post(f"{B}/challenge", headers=h,
                              json={"purpose": "pay", "device_id": bad})
        assert r.status_code == 422, bad
        r = await client.post(f"{B}/unlock/challenge",
                              json={"device_id": bad, "refresh_token": refresh})
        assert r.status_code == 422, bad
    for purpose in ("bogus", "unlock"):
        r = await client.post(f"{B}/challenge", headers=h,
                              json={"purpose": purpose, "device_id": DEV})
        assert r.status_code == 422, purpose


@pytest.mark.asyncio
async def test_unlock_challenge_garbage_refresh_401(client):
    r = await client.post(f"{B}/unlock/challenge",
                          json={"device_id": DEV, "refresh_token": "not-a-jwt"})
    assert r.status_code == 401, r.text
    assert r.json()["error"]["code"] == "INVALID_TOKEN"


@pytest.mark.asyncio
async def test_replayed_nonce_challenge_expired(client, db_session):
    user, h, _ = await _seed(db_session, client)
    key = FakeDeviceKey()
    assert (await _enroll(client, user, h, key)).status_code == 200
    body = await _verify_body(client, user, h, key)
    assert (await client.post(f"{B}/verify", headers=h, json=body)).status_code == 200
    r = await client.post(f"{B}/verify", headers=h, json=body)
    assert r.status_code == 410
    assert r.json()["error"]["code"] == "CHALLENGE_EXPIRED"


@pytest.mark.asyncio
async def test_verify_not_enrolled_404(client, db_session):
    user, h, _ = await _seed(db_session, client)
    body = await _verify_body(client, user, h, FakeDeviceKey())
    r = await client.post(f"{B}/verify", headers=h, json=body)
    assert r.json()["error"]["code"] == "BIOMETRIC_NOT_ENROLLED"
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_enroll_wrong_pin_401(client, db_session):
    user, h, _ = await _seed(db_session, client)
    r = await _enroll(client, user, h, FakeDeviceKey(), pin="0000")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "INVALID_PIN"


@pytest.mark.asyncio
async def test_locked_user_423_on_unlock_and_verify(client, db_session):
    user, h, refresh = await _seed(db_session, client)
    key = FakeDeviceKey()
    assert (await _enroll(client, user, h, key)).status_code == 200
    unlock_body = await _unlock_body(client, user, refresh, key)
    verify_body = await _verify_body(client, user, h, key)
    await client._fake_redis.set(f"pin_locked:{user.id}", "1", ex=60)
    r = await client.post(f"{B}/unlock", json=unlock_body)
    assert r.status_code == 423, r.text
    assert r.json()["error"]["code"] == "PIN_LOCKED"
    r = await client.post(f"{B}/verify", headers=h, json=verify_body)
    assert r.status_code == 423, r.text
    assert r.json()["error"]["code"] == "PIN_LOCKED"


@pytest.mark.asyncio
async def test_bearer_routes_require_auth(client):
    r = await client.post(f"{B}/challenge", json={"purpose": "pay", "device_id": DEV})
    assert r.status_code in (401, 403)


@pytest.mark.asyncio
async def test_delete_revokes(client, db_session):
    user, h, _ = await _seed(db_session, client)
    assert (await _enroll(client, user, h, FakeDeviceKey())).status_code == 200
    r = await client.delete(B, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {"enabled": False, "key_id": None}
    me = (await client.get("/api/v1/auth/me", headers=h)).json()["data"]
    assert me["biometric_enabled"] is False
    assert me["biometric_device_id"] is None


# ---------------------------------------------------------------- security alert


def _capture_dispatch(monkeypatch, *, raises=False):
    import app.api.v1.endpoints.biometric as mod

    calls: list[dict] = []

    def _fake(**kw):
        calls.append(kw)
        if raises:
            raise RuntimeError("broker down")

    monkeypatch.setattr(mod, "dispatch_delay", _fake)
    return calls


@pytest.mark.asyncio
async def test_enroll_queues_security_alert(client, db_session, monkeypatch):
    calls = _capture_dispatch(monkeypatch)
    user, h, _ = await _seed(db_session, client)
    r = await _enroll(client, user, h, FakeDeviceKey())
    assert r.status_code == 200
    assert len(calls) == 1
    kw = calls[0]
    assert kw["event"] == "biometric_enabled"
    assert kw["user_id"] == str(user.id)
    assert kw["user_email"] == user.email
    assert kw["context"] == {"method": "Face ID", "device": "an iPhone"}


@pytest.mark.asyncio
async def test_enroll_alert_skips_email_when_unverified(client, db_session, monkeypatch):
    calls = _capture_dispatch(monkeypatch)
    user, h, _ = await _seed(db_session, client)
    user.email_verified = False
    db_session.commit()
    r = await _enroll(client, user, h, FakeDeviceKey())
    assert r.status_code == 200
    assert len(calls) == 1 and calls[0]["user_email"] == ""


@pytest.mark.asyncio
async def test_enroll_failure_queues_no_alert(client, db_session, monkeypatch):
    calls = _capture_dispatch(monkeypatch)
    user, h, _ = await _seed(db_session, client)
    r = await _enroll(client, user, h, FakeDeviceKey(), pin="0000")
    assert r.status_code == 401
    assert calls == []


@pytest.mark.asyncio
async def test_enroll_succeeds_when_alert_queue_fails(client, db_session, monkeypatch):
    calls = _capture_dispatch(monkeypatch, raises=True)
    user, h, _ = await _seed(db_session, client)
    r = await _enroll(client, user, h, FakeDeviceKey())
    assert r.status_code == 200
    assert len(calls) == 1


import re  # noqa: E402

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


@pytest.mark.asyncio
async def test_enroll_response_has_key_id(client, db_session):
    user, h, _ = await _seed(db_session, client)
    r = await _enroll(client, user, h, FakeDeviceKey())
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["enabled"] is True
    assert _UUID_RE.match(data["key_id"])


@pytest.mark.asyncio
async def test_unlock_response_has_key_id(client, db_session):
    user, h, refresh = await _seed(db_session, client)
    key = FakeDeviceKey()
    enrolled = (await _enroll(client, user, h, key)).json()["data"]["key_id"]
    r = await client.post(f"{B}/unlock", json=await _unlock_body(client, user, refresh, key))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["key_id"] == enrolled


@pytest.mark.asyncio
async def test_status_returns_key_id_for_this_device(client, db_session):
    user, h, _ = await _seed(db_session, client)
    enrolled = (await _enroll(client, user, h, FakeDeviceKey())).json()["data"]["key_id"]
    r = await client.get(f"{B}?device_id={DEV}", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {"enabled": True, "key_id": enrolled}


@pytest.mark.asyncio
async def test_status_hides_key_id_for_other_device(client, db_session):
    user, h, _ = await _seed(db_session, client)
    assert (await _enroll(client, user, h, FakeDeviceKey())).status_code == 200
    r = await client.get(f"{B}?device_id=dev_bbbbbbbbbbbbbbbb", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {"enabled": True, "key_id": None}


@pytest.mark.asyncio
async def test_status_not_enrolled(client, db_session):
    _, h, _ = await _seed(db_session, client)
    r = await client.get(f"{B}?device_id={DEV}", headers=h)
    assert r.json()["data"] == {"enabled": False, "key_id": None}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bio", "login", "expected"),
    [(True, True, True), (True, False, False), (False, True, False), (False, False, False)],
)
async def test_me_biometric_login_available_needs_both_flags(
    client, db_session, monkeypatch, bio, login, expected
):
    _, h, _ = await _seed(db_session, client)
    monkeypatch.setattr(settings, "AUTH_BIOMETRIC_ENABLED", bio)
    monkeypatch.setattr(settings, "AUTH_BIOMETRIC_LOGIN_ENABLED", login, raising=False)
    me = (await client.get("/api/v1/auth/me", headers=h)).json()["data"]
    assert me["biometric_login_available"] is expected
