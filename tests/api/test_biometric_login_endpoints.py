"""Passwordless biometric login endpoints (spec 6.3, 6.5): no bearer, verified-pair limits."""

from uuid import uuid4

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_db, get_redis, get_token_store
from app.core.config import settings
from app.core.limiter import limiter
from app.core.security import create_access_token, hash_password, hash_pin
from app.db.models.user import KycLevel, User
from app.main import app
from app.services.biometric_crypto import build_message_v2
from app.services.token_store import RedisTokenStore
from tests.biometric_helpers import FakeDeviceKey

B = "/api/v1/auth/biometric"
DEV = "dev_aaaaaaaaaaaaaaaa"
PIN = "1357"
BAD_UUID_BODY = {"key_id": "not-a-uuid", "device_id": DEV}


@pytest_asyncio.fixture
async def make_client(db_session, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_BIOMETRIC_ENABLED", True)
    monkeypatch.setattr(settings, "AUTH_BIOMETRIC_LOGIN_ENABLED", True)
    fake_redis = FakeRedis(decode_responses=True)

    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = lambda: RedisTokenStore(redis=fake_redis)
    app.dependency_overrides[get_redis] = lambda: fake_redis
    limiter.enabled = True
    limiter.reset()
    clients: list[AsyncClient] = []

    def _make(ip: str = "10.0.0.1") -> AsyncClient:
        c = AsyncClient(transport=ASGITransport(app=app, client=(ip, 1234)), base_url="http://test")
        c._fake_redis = fake_redis  # type: ignore[attr-defined]
        clients.append(c)
        return c

    yield _make
    for c in clients:
        await c.aclose()
    limiter.reset()
    await fake_redis.aclose()
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client(make_client):
    return make_client()


def _mk_user(db_session, n: int, **kw) -> User:
    user = User(
        phone=f"+23480333333{n:02d}",
        email=f"bio-login-{n}@example.com",
        full_name="Bio Login",
        password_hash=hash_password("Secret1!"),
        referral_code=f"BL{uuid4().hex[:5].upper()}",
        kyc_level=KycLevel.tier_1,
        email_verified=True,
        is_phone_verified=True,
        pin_hash=hash_pin(PIN),
        is_active=True,
        **kw,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


async def _enrolled(client, db_session, n=1, device=DEV):
    """Create a user, enrol a key over the API. Returns (user, key, key_id, headers)."""
    from app.services.biometric_crypto import build_message

    user = _mk_user(db_session, n)
    h = {"Authorization": f"Bearer {create_access_token(subject=str(user.id))}"}
    key = FakeDeviceKey()
    r = await client.post(
        f"{B}/challenge", headers=h, json={"purpose": "enroll", "device_id": device}
    )
    nonce = r.json()["data"]["nonce"]
    r = await client.post(
        f"{B}/enroll",
        headers=h,
        json={
            "device_id": device,
            "public_key": key.public_b64,
            "platform": "ios",
            "biometric_type": "face_id",
            "pin": PIN,
            "nonce": nonce,
            "signature": key.sign(
                build_message(purpose="enroll", nonce=nonce, user_id=str(user.id), device_id=device)
            ),
        },
    )
    assert r.status_code == 200, r.text
    return user, key, r.json()["data"]["key_id"], h


async def _chal(client, key_id, device=DEV):
    return await client.post(f"{B}/login/challenge", json={"key_id": key_id, "device_id": device})


async def _login_body(client, key, key_id, device=DEV, sig_key=None):
    r = await _chal(client, key_id, device)
    assert r.status_code == 200, r.text
    nonce = r.json()["data"]["nonce"]
    signer = sig_key or key
    return {
        "key_id": key_id,
        "device_id": device,
        "nonce": nonce,
        "signature": signer.sign(build_message_v2(nonce=nonce, key_id=key_id, device_id=device)),
        "biometric_type": "face_id",
    }


@pytest.mark.asyncio
async def test_login_flow_200_shape(client, db_session):
    user, key, kid, _ = await _enrolled(client, db_session)
    body = await _login_body(client, key, kid)
    r = await client.post(f"{B}/login", json=body)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["success"] is True and j["error"] is None
    assert j["data"]["next_action"] == "tokens_issued"
    assert j["data"]["tokens"]["access_token"] and j["data"]["tokens"]["refresh_token"]
    assert j["data"]["key_id"] == kid
    assert j["data"]["email"] == user.email


@pytest.mark.asyncio
async def test_challenge_200_shape(client, db_session):
    _, _, kid, _ = await _enrolled(client, db_session)
    r = await _chal(client, kid)
    assert r.status_code == 200
    assert r.json()["data"]["expires_in"] == 60 and r.json()["data"]["nonce"]


@pytest.mark.asyncio
async def test_no_bearer_needed(client, db_session):
    _, key, kid, _ = await _enrolled(client, db_session)
    body = await _login_body(client, key, kid)  # no Authorization header sent
    assert (await client.post(f"{B}/login", json=body)).status_code == 200


@pytest.mark.asyncio
async def test_gate_routed_login_key_id_null(client, db_session):
    user, key, kid, _ = await _enrolled(client, db_session)
    user.email_verified = False
    db_session.commit()
    body = await _login_body(client, key, kid)
    r = await client.post(f"{B}/login", json=body)
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["next_action"] == "email_verification_required"
    assert d["key_id"] is None and d["tokens"] is None


@pytest.mark.asyncio
async def test_biometric_disabled_503_before_lookup(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_BIOMETRIC_ENABLED", False)
    from app.services import biometric_service as bs

    def boom(*a, **k):
        raise AssertionError("lookup must not run when disabled")

    monkeypatch.setattr(bs.BiometricService, "resolve_login_key", boom)
    for path, extra in (
        ("login/challenge", {}),
        ("login", {"nonce": "n", "signature": "s", "biometric_type": "face_id"}),
    ):
        r = await client.post(
            f"{B}/{path}", json={"key_id": str(uuid4()), "device_id": DEV, **extra}
        )
        assert r.status_code == 503, r.text
        assert r.json()["error"]["code"] == "BIOMETRIC_DISABLED"


@pytest.mark.asyncio
async def test_login_flag_off_503(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_BIOMETRIC_LOGIN_ENABLED", False)
    r = await _chal(client, str(uuid4()))
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "BIOMETRIC_LOGIN_DISABLED"
    assert r.json()["error"]["message"] == "Biometric sign in is temporarily disabled"


@pytest.mark.asyncio
async def test_flag_off_between_challenge_and_login_503(client, db_session, monkeypatch):
    _, key, kid, _ = await _enrolled(client, db_session)
    body = await _login_body(client, key, kid)
    monkeypatch.setattr(settings, "AUTH_BIOMETRIC_LOGIN_ENABLED", False)
    r = await client.post(f"{B}/login", json=body)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "BIOMETRIC_LOGIN_DISABLED"


@pytest.mark.asyncio
async def test_unknown_key_and_device_mismatch_404(client, db_session):
    _, _, kid, _ = await _enrolled(client, db_session)
    for r in (await _chal(client, str(uuid4())), await _chal(client, kid, "dev_bbbbbbbbbbbbbbbb")):
        assert r.status_code == 404, r.text
        assert r.json()["error"]["code"] == "BIOMETRIC_NOT_ENROLLED"


@pytest.mark.asyncio
async def test_disabled_user_403(client, db_session):
    user, _, kid, _ = await _enrolled(client, db_session)
    user.is_active = False
    db_session.commit()
    r = await _chal(client, kid)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "ACCOUNT_DISABLED"


@pytest.mark.asyncio
async def test_pin_locked_423(client, db_session):
    user, _, kid, _ = await _enrolled(client, db_session)
    await client._fake_redis.set(f"pin_locked:{user.id}", "1", ex=60)
    r = await _chal(client, kid)
    assert r.status_code == 423
    assert r.json()["error"]["code"] == "PIN_LOCKED"


@pytest.mark.asyncio
async def test_paused_423(client, db_session):
    _, _, kid, _ = await _enrolled(client, db_session)
    await client._fake_redis.set(f"bio_login_paused:{kid}", "1", ex=60)
    r = await _chal(client, kid)
    assert r.status_code == 423
    assert r.json()["error"]["code"] == "BIOMETRIC_PAUSED"
    assert r.json()["error"]["message"] == "Biometric sign in is paused for a short while"


@pytest.mark.asyncio
async def test_validation_422(client):
    for body in (
        BAD_UUID_BODY,
        {"key_id": str(uuid4()), "device_id": "dev|aaaaaaaaaaaaaaaaaaaa"},
        {"key_id": str(uuid4()), "device_id": "short"},
    ):
        assert (await client.post(f"{B}/login/challenge", json=body)).status_code == 422
        r = await client.post(
            f"{B}/login", json={**body, "nonce": "n", "signature": "s", "biometric_type": "face_id"}
        )
        assert r.status_code == 422


@pytest.mark.asyncio
async def test_replayed_nonce_410(client, db_session):
    _, key, kid, _ = await _enrolled(client, db_session)
    body = await _login_body(client, key, kid)
    assert (await client.post(f"{B}/login", json=body)).status_code == 200
    r = await client.post(f"{B}/login", json=body)
    assert r.status_code == 410
    assert r.json()["error"]["code"] == "CHALLENGE_EXPIRED"


@pytest.mark.asyncio
async def test_bad_signature_401(client, db_session):
    _, key, kid, _ = await _enrolled(client, db_session)
    body = await _login_body(client, key, kid, sig_key=FakeDeviceKey())
    r = await client.post(f"{B}/login", json=body)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "BIOMETRIC_INVALID_SIGNATURE"


@pytest.mark.asyncio
async def test_rate_limit_per_verified_user_10(client, db_session):
    _, _, kid, _ = await _enrolled(client, db_session)
    for _ in range(10):
        assert (await _chal(client, kid)).status_code == 200
    r = await _chal(client, kid)
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "RATE_LIMITED"
    assert r.json()["error"]["details"]["retry_after_seconds"] >= 1


@pytest.mark.asyncio
async def test_user_bucket_follows_user_across_ips(make_client, db_session):
    a, b = make_client("10.0.0.1"), make_client("10.0.0.2")
    _, _, kid, _ = await _enrolled(a, db_session)
    for _ in range(10):
        assert (await _chal(a, kid)).status_code == 200
    assert (await _chal(b, kid)).status_code == 429


@pytest.mark.asyncio
async def test_key_id_without_device_burns_only_ip_bucket(make_client, db_session):
    attacker, victim = make_client("10.0.0.9"), make_client("10.0.0.1")
    _, _, kid, _ = await _enrolled(victim, db_session)
    for _ in range(12):
        r = await _chal(attacker, kid, "dev_bbbbbbbbbbbbbbbb")
        assert r.status_code == 404  # IP bucket (30), not the user bucket (10)
    for _ in range(10):
        assert (await _chal(victim, kid)).status_code == 200


@pytest.mark.asyncio
async def test_ip_limit_30(client):
    for _ in range(30):
        assert (await _chal(client, str(uuid4()))).status_code == 404
    r = await _chal(client, str(uuid4()))
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "RATE_LIMITED"


@pytest.mark.asyncio
async def test_verify_pin_required_403(client, db_session):
    from app.services.biometric_crypto import build_message

    user, key, kid, h = await _enrolled(client, db_session)
    bsid = "a" * 32
    # No marker for this bsid: blocked (fail closed), nothing to pre-set.
    h = {
        "Authorization": f"Bearer {create_access_token(subject=str(user.id), extra={'bsid': bsid})}"
    }
    r = await client.post(f"{B}/challenge", headers=h, json={"purpose": "pay", "device_id": DEV})
    nonce = r.json()["data"]["nonce"]
    r = await client.post(
        f"{B}/verify",
        headers=h,
        json={
            "device_id": DEV,
            "nonce": nonce,
            "signature": key.sign(
                build_message(purpose="pay", nonce=nonce, user_id=str(user.id), device_id=DEV)
            ),
        },
    )
    assert r.status_code == 403, r.text
    assert r.json()["error"]["code"] == "PIN_REQUIRED"
    assert r.json()["error"]["message"] == (
        "Enter your PIN to approve your first payment after signing in"
    )


async def _pin_verify(client, headers) -> str:
    r = await client.post("/api/v1/auth/pin/verify", json={"pin": PIN}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["data"]["pin_token"]


@pytest.mark.asyncio
async def test_old_pin_token_rejected_after_biometric_login_until_pin_entered(client, db_session):
    user, key, kid, h = await _enrolled(client, db_session)
    old_token = await _pin_verify(client, h)  # minted BEFORE the biometric login
    body = await _login_body(client, key, kid)
    r = await client.post(f"{B}/login", json=body)
    assert r.status_code == 200, r.text
    new_h = {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}

    fund = {"amount": "5000.00"}
    r = await client.post(
        "/api/v1/wallet/fund",
        json=fund,
        headers={**new_h, "X-Pin-Token": old_token, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 403, r.text
    assert r.json()["error"]["code"] == "PIN_REQUIRED"
    assert r.json()["error"]["message"] == (
        "Enter your PIN to approve your first payment after signing in"
    )

    # Garbage tokens keep 401, block or not.
    r = await client.post(
        "/api/v1/wallet/fund",
        json=fund,
        headers={**new_h, "X-Pin-Token": "garbage", "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "INVALID_PIN_TOKEN"

    fresh = await _pin_verify(client, new_h)  # clears the block
    r = await client.post(
        "/api/v1/wallet/fund",
        json=fund,
        headers={**new_h, "X-Pin-Token": fresh, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_pin_token_unaffected_without_block(client, db_session):
    _, _, _, h = await _enrolled(client, db_session)
    token = await _pin_verify(client, h)
    r = await client.post(
        "/api/v1/wallet/fund",
        json={"amount": "5000.00"},
        headers={**h, "X-Pin-Token": token, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_login_challenge_422_does_not_mention_login_fields(client):
    r = await client.post(f"{B}/login/challenge", json={"key_id": "not-a-uuid", "device_id": DEV})
    assert r.status_code == 422
    text = r.text.lower()
    assert "nonce" not in text and "signature" not in text
    details = r.json()["error"]["details"]
    assert len(details) == 1 and details[0]["loc"] == ["body", "key_id"]


@pytest.mark.asyncio
async def test_deeply_nested_text_plain_body_is_not_a_500(client):
    body = "[" * 300_000 + "]" * 300_000
    r = await client.post(
        f"{B}/login/challenge", content=body, headers={"Content-Type": "text/plain"}
    )
    assert r.status_code in (400, 422), r.status_code


# --- First-payment PIN block is bound to the biometric sign-in session (bsid) ---

FUND = {"amount": "5000.00"}


def _bearer(tokens: dict) -> dict:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


async def _bio_session(client, key, kid) -> dict:
    r = await client.post(f"{B}/login", json=await _login_body(client, key, kid))
    assert r.status_code == 200, r.text
    return r.json()["data"]["tokens"]


async def _password_session(client, user) -> dict:
    r = await client.post("/api/v1/auth/login", json={"phone": user.phone, "password": "Secret1!"})
    assert r.status_code == 200, r.text
    return r.json()["data"]["tokens"]


async def _pay_verify(client, key, user, headers):
    from app.services.biometric_crypto import build_message

    r = await client.post(
        f"{B}/challenge", headers=headers, json={"purpose": "pay", "device_id": DEV}
    )
    nonce = r.json()["data"]["nonce"]
    return await client.post(
        f"{B}/verify",
        headers=headers,
        json={
            "device_id": DEV,
            "nonce": nonce,
            "signature": key.sign(
                build_message(purpose="pay", nonce=nonce, user_id=str(user.id), device_id=DEV)
            ),
        },
    )


async def _fund(client, headers, pin_token):
    return await client.post(
        "/api/v1/wallet/fund",
        json=FUND,
        headers={**headers, "X-Pin-Token": pin_token, "Idempotency-Key": str(uuid4())},
    )


@pytest.mark.asyncio
async def test_pin_in_other_session_does_not_clear_block(client, db_session):
    user, key, kid, _ = await _enrolled(client, db_session)
    a = await _bio_session(client, key, kid)
    b = await _password_session(client, user)
    old_pin_token = await _pin_verify(client, _bearer(a))  # minted in A, cleared below
    # Re-arm A's block (the PIN above cleared it) by logging in biometrically again.
    a = await _bio_session(client, key, kid)
    b_pin_token = await _pin_verify(client, _bearer(b))  # PIN typed in session B

    r = await _pay_verify(client, key, user, _bearer(a))
    assert r.status_code == 403, r.text
    assert r.json()["error"]["code"] == "PIN_REQUIRED"
    r = await _fund(client, _bearer(a), old_pin_token)
    assert r.status_code == 403 and r.json()["error"]["code"] == "PIN_REQUIRED"
    r = await _fund(client, _bearer(a), b_pin_token)
    assert r.status_code == 403 and r.json()["error"]["code"] == "PIN_REQUIRED"


@pytest.mark.asyncio
async def test_pin_in_same_session_clears_block(client, db_session):
    user, key, kid, _ = await _enrolled(client, db_session)
    a = await _bio_session(client, key, kid)
    r = await _pay_verify(client, key, user, _bearer(a))
    assert r.status_code == 403 and r.json()["error"]["code"] == "PIN_REQUIRED"
    await _pin_verify(client, _bearer(a))
    r = await _pay_verify(client, key, user, _bearer(a))
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_bsid_survives_refresh_rotation(client, db_session):
    from app.core.security import decode_token

    user, key, kid, _ = await _enrolled(client, db_session)
    a = await _bio_session(client, key, kid)
    bsid = decode_token(a["access_token"])["bsid"]
    r = await client.post("/api/v1/auth/refresh", json={"refresh_token": a["refresh_token"]})
    assert r.status_code == 200, r.text
    rotated = r.json()["data"]
    assert decode_token(rotated["access_token"])["bsid"] == bsid
    assert decode_token(rotated["refresh_token"])["bsid"] == bsid

    r = await _pay_verify(client, key, user, _bearer(rotated))
    assert r.status_code == 403 and r.json()["error"]["code"] == "PIN_REQUIRED"
    await _pin_verify(client, _bearer(rotated))
    r = await _pay_verify(client, key, user, _bearer(rotated))
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_bsid_survives_pin_login_and_unlock_rotation(client, db_session, monkeypatch):
    from app.core.security import decode_token
    from app.services.biometric_crypto import build_message

    monkeypatch.setattr(settings, "AUTH_PIN_LOGIN_ENABLED", True)
    user, key, kid, _ = await _enrolled(client, db_session)
    a = await _bio_session(client, key, kid)
    bsid = decode_token(a["access_token"])["bsid"]

    # Unlock rotation (biometric): same bsid, block still applies.
    r = await client.post(
        f"{B}/unlock/challenge", json={"device_id": DEV, "refresh_token": a["refresh_token"]}
    )
    assert r.status_code == 200, r.text
    nonce = r.json()["data"]["nonce"]
    r = await client.post(
        f"{B}/unlock",
        json={
            "refresh_token": a["refresh_token"],
            "device_id": DEV,
            "nonce": nonce,
            "signature": key.sign(
                build_message(purpose="unlock", nonce=nonce, user_id=str(user.id), device_id=DEV)
            ),
        },
    )
    assert r.status_code == 200, r.text
    unlocked = r.json()["data"]["tokens"]
    assert decode_token(unlocked["access_token"])["bsid"] == bsid
    assert decode_token(unlocked["refresh_token"])["bsid"] == bsid
    r = await _pay_verify(client, key, user, _bearer(unlocked))
    assert r.status_code == 403 and r.json()["error"]["code"] == "PIN_REQUIRED"

    # PIN-login rotation: same bsid, and the PIN clears that session's block.
    r = await client.post(
        "/api/v1/auth/pin-login",
        json={"refresh_token": unlocked["refresh_token"], "pin": PIN},
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]["tokens"]
    assert decode_token(data["access_token"])["bsid"] == bsid
    assert decode_token(data["refresh_token"])["bsid"] == bsid
    assert await client._fake_redis.exists(f"bio_pay_ok:{user.id}:{bsid}") == 1


@pytest.mark.asyncio
async def test_password_session_never_blocked(client, db_session):
    user, key, kid, _ = await _enrolled(client, db_session)
    await _bio_session(client, key, kid)  # a blocked biometric session exists
    b = await _password_session(client, user)
    token = await _pin_verify(client, _bearer(b))
    # Another password session, with a pin_token minted earlier.
    r = await _fund(client, _bearer(b), token)
    assert r.status_code == 200, r.text
    from app.core.security import decode_token

    assert "bsid" not in decode_token(b["access_token"])


@pytest.mark.asyncio
async def test_pin_login_marks_only_its_bsid(client, db_session, monkeypatch):
    from app.core.security import decode_token

    monkeypatch.setattr(settings, "AUTH_PIN_LOGIN_ENABLED", True)
    user, key, kid, _ = await _enrolled(client, db_session)
    a = await _bio_session(client, key, kid)
    a2 = await _bio_session(client, key, kid)  # a second biometric session
    b = await _password_session(client, user)
    bsid_a = decode_token(a["access_token"])["bsid"]
    bsid_a2 = decode_token(a2["access_token"])["bsid"]
    assert bsid_a != bsid_a2

    # pin-login with the password session's refresh clears nothing.
    r = await client.post(
        "/api/v1/auth/pin-login", json={"refresh_token": b["refresh_token"], "pin": PIN}
    )
    assert r.status_code == 200, r.text
    rd = client._fake_redis
    assert await rd.exists(f"bio_pay_ok:{user.id}:{bsid_a}") == 0
    assert await rd.exists(f"bio_pay_ok:{user.id}:{bsid_a2}") == 0

    # pin-login with A's refresh marks only A.
    r = await client.post(
        "/api/v1/auth/pin-login", json={"refresh_token": a["refresh_token"], "pin": PIN}
    )
    assert r.status_code == 200, r.text
    assert await rd.exists(f"bio_pay_ok:{user.id}:{bsid_a}") == 1
    assert await rd.exists(f"bio_pay_ok:{user.id}:{bsid_a2}") == 0


@pytest.mark.asyncio
async def test_gate_routed_login_sets_unbound_block_for_bsidless_sessions(client, db_session):
    user, key, kid, h = await _enrolled(client, db_session)
    pin_token = await _pin_verify(client, h)
    user.email_verified = False
    db_session.commit()
    r = await client.post(f"{B}/login", json=await _login_body(client, key, kid))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["next_action"] == "email_verification_required"
    assert r.json()["data"]["tokens"] is None
    rd = client._fake_redis
    assert await rd.exists(f"bio_pay_block:{user.id}") == 1
    user.email_verified = True
    db_session.commit()

    # A bsid-less session (h) is blocked on biometric pay and on a money route.
    r = await _pay_verify(client, key, user, h)
    assert r.status_code == 403 and r.json()["error"]["code"] == "PIN_REQUIRED"
    r = await _fund(client, h, pin_token)
    assert r.status_code == 403 and r.json()["error"]["code"] == "PIN_REQUIRED"

    # A bsid session is governed by its own marker, not the unbound key.
    bs = {
        "Authorization": "Bearer "
        + create_access_token(subject=str(user.id), extra={"bsid": "c" * 32})
    }
    r = await _pay_verify(client, key, user, bs)
    assert r.status_code == 403 and r.json()["error"]["code"] == "PIN_REQUIRED"
    await rd.set(f"bio_pay_ok:{user.id}:{'c' * 32}", "1", ex=3600)
    r = await _pay_verify(client, key, user, bs)
    assert r.status_code == 200, r.text

    # Any PIN check clears the unbound block.
    await _pin_verify(client, h)
    assert await rd.exists(f"bio_pay_block:{user.id}") == 0
    r = await _pay_verify(client, key, user, h)
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_legacy_per_user_key_blocks_bsidless_session(client, db_session):
    user, key, kid, h = await _enrolled(client, db_session)
    await client._fake_redis.set(f"bio_pay_block:{user.id}", "1", ex=3600)
    r = await _pay_verify(client, key, user, h)
    assert r.status_code == 403 and r.json()["error"]["code"] == "PIN_REQUIRED"


async def _enroll_in_session(client, user, headers, key, pin):
    from app.services.biometric_crypto import build_message

    r = await client.post(
        f"{B}/challenge", headers=headers, json={"purpose": "enroll", "device_id": DEV}
    )
    nonce = r.json()["data"]["nonce"]
    return await client.post(
        f"{B}/enroll",
        headers=headers,
        json={
            "device_id": DEV,
            "public_key": key.public_b64,
            "platform": "ios",
            "biometric_type": "face_id",
            "pin": pin,
            "nonce": nonce,
            "signature": key.sign(
                build_message(purpose="enroll", nonce=nonce, user_id=str(user.id), device_id=DEV)
            ),
        },
    )


@pytest.mark.asyncio
async def test_enroll_marks_only_the_callers_bsid_session(client, db_session):
    from app.core.security import decode_token

    user, key, kid, _ = await _enrolled(client, db_session)
    a = await _bio_session(client, key, kid)
    b = await _bio_session(client, key, kid)
    bsid_a = decode_token(a["access_token"])["bsid"]
    rd = client._fake_redis
    r = await _pay_verify(client, key, user, _bearer(a))
    assert r.status_code == 403 and r.json()["error"]["code"] == "PIN_REQUIRED"

    new_key = FakeDeviceKey()
    r = await _enroll_in_session(client, user, _bearer(a), new_key, PIN)
    assert r.status_code == 200, r.text
    assert await rd.exists(f"bio_pay_ok:{user.id}:{bsid_a}") == 1

    # A pays on the new key with no second PIN; B (same user) is still blocked.
    r = await _pay_verify(client, new_key, user, _bearer(a))
    assert r.status_code == 200, r.text
    r = await _pay_verify(client, new_key, user, _bearer(b))
    assert r.status_code == 403 and r.json()["error"]["code"] == "PIN_REQUIRED"


@pytest.mark.asyncio
async def test_enroll_with_wrong_pin_sets_no_marker(client, db_session):
    from app.core.security import decode_token

    user, key, kid, _ = await _enrolled(client, db_session)
    a = await _bio_session(client, key, kid)
    bsid_a = decode_token(a["access_token"])["bsid"]
    r = await _enroll_in_session(client, user, _bearer(a), FakeDeviceKey(), "0000")
    assert r.status_code >= 400
    assert await client._fake_redis.exists(f"bio_pay_ok:{user.id}:{bsid_a}") == 0
    r = await _pay_verify(client, key, user, _bearer(a))
    assert r.status_code == 403 and r.json()["error"]["code"] == "PIN_REQUIRED"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["suspended", "closed"])
async def test_suspended_or_closed_user_403_account_suspended(client, db_session, state):
    """AML Task 5a: no token by biometric sign-in for a suspended or closed user."""
    from app.db.models._enums import UserAccessState

    user, _, kid, _ = await _enrolled(client, db_session)
    user.access_state = UserAccessState(state)
    db_session.commit()
    r = await _chal(client, kid)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "ACCOUNT_SUSPENDED"
