"""'This was not me' link: token helpers, alert wiring on login, not-me endpoint."""
# ruff: noqa: F811
# (client fixtures are imported from the login endpoint tests)

from datetime import timedelta

from uuid import UUID

import pytest

import app.api.v1.endpoints.biometric as bio_mod
from app.core.config import settings
from app.core.security import (
    InvalidBioNotMeToken,
    create_bio_not_me_token,
    create_pin_setup_token,
    verify_bio_not_me_token,
)
from app.db.models.biometric_key import BiometricKey
from app.db.models.user import User
from app.services.token_store import RedisTokenStore
from tests.api.test_biometric_login_endpoints import (  # noqa: F401
    B,
    _enrolled,
    _login_body,
    client,
    make_client,
)

NOT_ME = f"{B}/not-me"
GONE = "This link has expired or was already used"
DONE = (
    "Done. We signed you out everywhere and turned off biometric sign in. "
    "We recommend resetting your password from the app."
)


def _capture(monkeypatch, *, raises=False):
    calls: list[dict] = []

    def _fake(**kw):
        calls.append(kw)
        if raises:
            raise RuntimeError("broker down")

    monkeypatch.setattr(bio_mod, "dispatch_delay", _fake)
    return calls


def _sign_in_calls(calls):
    return [c for c in calls if c["event"] == "biometric_sign_in"]


# ─── token helpers ───────────────────────────────────────────────────────


def test_token_roundtrip_and_claims():
    t = create_bio_not_me_token(user_id="u-1")
    claims = verify_bio_not_me_token(t)
    assert claims["sub"] == "u-1" and claims["scope"] == "bio-not-me" and claims["jti"]
    assert claims["exp"] - claims["iat"] == 7 * 86400


def test_token_wrong_scope_and_garbage_rejected():
    with pytest.raises(InvalidBioNotMeToken):
        verify_bio_not_me_token(create_pin_setup_token(user_id="u-1"))
    with pytest.raises(InvalidBioNotMeToken):
        verify_bio_not_me_token("not.a.jwt")
    with pytest.raises(InvalidBioNotMeToken):
        verify_bio_not_me_token(
            create_bio_not_me_token(user_id="u", expires_in=timedelta(seconds=-5))
        )


# ─── alert on login ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sign_in_alert_enqueued_once_on_success(client, db_session, monkeypatch):
    calls = _capture(monkeypatch)
    user, key, kid, _ = await _enrolled(client, db_session)
    calls.clear()
    body = await _login_body(client, key, kid)
    r = await client.post(f"{B}/login", json=body)
    assert r.status_code == 200, r.text
    sent = _sign_in_calls(calls)
    assert len(sent) == 1
    kw = sent[0]
    assert kw["user_id"] == str(user.id)
    assert kw["user_email"] == user.email
    ctx = kw["context"]
    assert ctx["method"] == "Face ID" and ctx["device"] == "an iPhone"
    assert ctx["not_me_url"].startswith(f"{settings.MARKETING_BASE_URL}/not-me#t=")
    token = ctx["not_me_url"].split("#t=", 1)[1]
    claims = verify_bio_not_me_token(token)
    assert claims["sub"] == str(user.id)


@pytest.mark.asyncio
async def test_no_alert_on_failure(client, db_session, monkeypatch):
    from tests.biometric_helpers import FakeDeviceKey

    calls = _capture(monkeypatch)
    _, key, kid, _ = await _enrolled(client, db_session)
    calls.clear()
    # 401 bad signature
    bad = await _login_body(client, key, kid, sig_key=FakeDeviceKey())
    assert (await client.post(f"{B}/login", json=bad)).status_code == 401
    # 410 replayed nonce
    ok = await _login_body(client, key, kid)
    first = await client.post(f"{B}/login", json=ok)
    assert first.status_code == 200
    calls.clear()
    assert (await client.post(f"{B}/login", json=ok)).status_code == 410
    # 404 key deleted after the challenge was issued
    body = await _login_body(client, key, kid)
    db_session.query(BiometricKey).delete()
    db_session.commit()
    assert (await client.post(f"{B}/login", json=body)).status_code == 404
    assert _sign_in_calls(calls) == []


@pytest.mark.asyncio
async def test_no_alert_when_gate_routed_no_tokens(client, db_session, monkeypatch):
    calls = _capture(monkeypatch)
    user, key, kid, _ = await _enrolled(client, db_session)
    user.email_verified = False
    db_session.commit()
    calls.clear()
    body = await _login_body(client, key, kid)
    r = await client.post(f"{B}/login", json=body)
    assert r.status_code == 200 and r.json()["data"]["tokens"] is None
    assert _sign_in_calls(calls) == []


@pytest.mark.asyncio
async def test_alert_email_only_when_verified(client, db_session, monkeypatch):
    calls = _capture(monkeypatch)
    user, key, kid, _ = await _enrolled(client, db_session)
    # Verified at login time for the gates, flipped off right after challenge is not
    # possible; instead verify the helper path directly with an unverified user.
    user.email_verified = False
    db_session.commit()
    row = db_session.query(BiometricKey).filter_by(user_id=user.id).one()
    calls.clear()
    bio_mod._send_sign_in_alert(user, row, "face_id")
    sent = _sign_in_calls(calls)
    assert len(sent) == 1 and sent[0]["user_email"] == ""
    assert sent[0]["context"]["not_me_url"] == ""
    assert "http" not in str(sent[0]["context"]["time"])
    user.email_verified = True
    db_session.commit()
    calls.clear()
    bio_mod._send_sign_in_alert(user, row, "face_id")
    assert _sign_in_calls(calls)[0]["user_email"] == user.email


@pytest.mark.asyncio
async def test_alert_enqueue_failure_does_not_fail_login(client, db_session, monkeypatch, caplog):
    calls = _capture(monkeypatch)
    _, key, kid, _ = await _enrolled(client, db_session)
    _capture_raise = _capture(monkeypatch, raises=True)  # noqa: F841
    errors: list[dict] = []
    monkeypatch.setattr(
        bio_mod.logger, "error", lambda msg, **kw: errors.append({"msg": msg, **kw})
    )
    body = await _login_body(client, key, kid)
    r = await client.post(f"{B}/login", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["tokens"]["access_token"]
    assert len(errors) == 1
    assert errors[0]["metric"] == "biometric_sign_in_alert_enqueue_failed"
    assert errors[0]["msg"] == "biometric sign-in alert enqueue failed"
    assert calls is not None


# ─── not-me endpoint ─────────────────────────────────────────────────────


async def _signed_in(client, db_session, monkeypatch):
    _capture(monkeypatch)
    user, key, kid, _ = await _enrolled(client, db_session)
    body = await _login_body(client, key, kid)
    r = await client.post(f"{B}/login", json=body)
    assert r.status_code == 200
    return user, r.json()["data"]["tokens"]


@pytest.mark.asyncio
async def test_not_me_revokes_key_and_sessions(client, db_session, monkeypatch):
    user, tokens = await _signed_in(client, db_session, monkeypatch)
    store = RedisTokenStore(redis=client._fake_redis)
    from app.core.security import decode_token

    jti = decode_token(tokens["refresh_token"])["jti"]
    assert await store.is_valid(user_id=str(user.id), jti=jti)
    assert user.tokens_revoked_at is None
    token = create_bio_not_me_token(user_id=str(user.id))
    r = await client.post(NOT_ME, json={"token": token})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["success"] is True and j["data"] == {"message": DONE}
    assert not await store.is_valid(user_id=str(user.id), jti=jti)
    db_session.expire_all()
    assert db_session.query(User).filter_by(id=user.id).one().tokens_revoked_at is not None
    assert db_session.query(BiometricKey).filter_by(user_id=user.id).first() is None


@pytest.mark.asyncio
async def test_not_me_needs_no_bearer_and_ignores_flags(client, db_session, monkeypatch):
    user, _ = await _signed_in(client, db_session, monkeypatch)
    monkeypatch.setattr(settings, "AUTH_BIOMETRIC_ENABLED", False)
    monkeypatch.setattr(settings, "AUTH_BIOMETRIC_LOGIN_ENABLED", False)
    r = await client.post(NOT_ME, json={"token": create_bio_not_me_token(user_id=str(user.id))})
    assert r.status_code == 200, r.text
    assert db_session.query(BiometricKey).filter_by(user_id=user.id).first() is None


@pytest.mark.asyncio
async def test_not_me_reuse_410(client, db_session, monkeypatch):
    user, _ = await _signed_in(client, db_session, monkeypatch)
    token = create_bio_not_me_token(user_id=str(user.id))
    assert (await client.post(NOT_ME, json={"token": token})).status_code == 200
    r = await client.post(NOT_ME, json={"token": token})
    assert r.status_code == 410
    assert r.json()["error"]["code"] == "NOT_ME_LINK_INVALID"
    assert r.json()["error"]["message"] == GONE


@pytest.mark.asyncio
async def test_not_me_expired_410(client, db_session, monkeypatch):
    user, _ = await _signed_in(client, db_session, monkeypatch)
    token = create_bio_not_me_token(user_id=str(user.id), expires_in=timedelta(seconds=-5))
    r = await client.post(NOT_ME, json={"token": token})
    assert r.status_code == 410
    assert r.json()["error"]["code"] == "NOT_ME_LINK_INVALID"
    assert db_session.query(BiometricKey).filter_by(user_id=user.id).first() is not None


def _wrong_scope_tokens(user_id: str) -> dict[str, str]:
    from app.core.security import create_access_token, create_refresh_token
    from app.services.pin_service import PinService

    return {
        "pin_setup": create_pin_setup_token(user_id=user_id),
        "pin_token": PinService(db=None, redis=None).mint_pin_token(UUID(user_id)),
        "access": create_access_token(subject=user_id),
        "refresh": create_refresh_token(subject=user_id, jti="abc123"),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["pin_setup", "pin_token", "access", "refresh"])
async def test_not_me_wrong_scope_410(client, db_session, monkeypatch, kind):
    user, _ = await _signed_in(client, db_session, monkeypatch)
    token = _wrong_scope_tokens(str(user.id))[kind]
    r = await client.post(NOT_ME, json={"token": token})
    assert r.status_code == 410
    assert r.json()["error"]["code"] == "NOT_ME_LINK_INVALID"
    assert r.json()["error"]["message"] == GONE
    assert db_session.query(BiometricKey).filter_by(user_id=user.id).first() is not None


@pytest.mark.asyncio
async def test_not_me_kills_prior_access_token(client, db_session, monkeypatch):
    from datetime import UTC, datetime

    from app.core.security import create_access_token

    user, _ = await _signed_in(client, db_session, monkeypatch)
    access = create_access_token(
        subject=str(user.id), extra={"iat": datetime.now(UTC) - timedelta(minutes=5)}
    )
    h = {"Authorization": f"Bearer {access}"}
    assert (await client.get("/api/v1/auth/me", headers=h)).status_code == 200
    r = await client.post(NOT_ME, json={"token": create_bio_not_me_token(user_id=str(user.id))})
    assert r.status_code == 200
    assert (await client.get("/api/v1/auth/me", headers=h)).status_code == 401


@pytest.mark.asyncio
async def test_not_me_db_failure_releases_claim_then_retry_succeeds(
    client, db_session, monkeypatch
):
    from sqlalchemy.orm import Session

    user, _ = await _signed_in(client, db_session, monkeypatch)
    token = create_bio_not_me_token(user_id=str(user.id))
    real_commit = Session.commit
    state = {"n": 0}

    def _flaky(self):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("db blip")
        return real_commit(self)

    monkeypatch.setattr(Session, "commit", _flaky)
    with pytest.raises(RuntimeError):
        await client.post(NOT_ME, json={"token": token})
    assert db_session.query(BiometricKey).filter_by(user_id=user.id).first() is not None
    r = await client.post(NOT_ME, json={"token": token})
    assert r.status_code == 200, r.text
    assert db_session.query(BiometricKey).filter_by(user_id=user.id).first() is None


@pytest.mark.asyncio
async def test_not_me_unknown_user_is_idempotent_200(client, db_session):
    from uuid import uuid4

    r = await client.post(NOT_ME, json={"token": create_bio_not_me_token(user_id=str(uuid4()))})
    assert r.status_code == 200
    assert r.json()["data"] == {"message": DONE}


@pytest.mark.asyncio
async def test_not_me_token_length_422(client):
    r = await client.post(NOT_ME, json={"token": "x" * 4097})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_not_me_token_rejected_as_bearer(client, db_session, monkeypatch):
    user, _ = await _signed_in(client, db_session, monkeypatch)
    token = create_bio_not_me_token(user_id=str(user.id))
    r = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_not_me_rate_limit_5(client):
    for _ in range(5):
        r = await client.post(NOT_ME, json={"token": "garbage"})
        assert r.status_code == 410
    r = await client.post(NOT_ME, json={"token": "garbage"})
    assert r.status_code == 429
