"""Refresh-rotation reuse interval (session-resilience, backend C).

A refresh token that was just rotated out may be replayed for
``REFRESH_REUSE_GRACE_SECONDS`` and gets the SAME new pair back (a mobile
client whose response was lost in transit retries with the old token).
Outside the window, or after any "log out everywhere" signal, replay keeps
its old behaviour: INVALID_TOKEN + revoke_all.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_db, get_redis, get_token_store
from app.core.config import settings
from app.core.limiter import limiter
from app.core.security import (
    create_refresh_token,
    decode_token,
    hash_password,
    hash_pin,
)
from app.db.models.user import KycLevel, User
from app.main import app
from app.services.token_store import RedisTokenStore


@pytest_asyncio.fixture
async def ctx(db_session):
    fake_redis = FakeRedis(decode_responses=True)
    store = RedisTokenStore(redis=fake_redis)

    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = lambda: store
    app.dependency_overrides[get_redis] = lambda: fake_redis
    limiter.enabled = False
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c, store, fake_redis
    limiter.enabled = True
    await fake_redis.aclose()
    app.dependency_overrides.clear()


def _user(db_session) -> User:
    u = User(
        phone="+2348012345678",
        email=f"{uuid4().hex[:8]}@example.com",
        full_name="Grace User",
        password_hash=hash_password("Secret1!"),
        referral_code=f"GR{uuid4().hex[:5].upper()}",
        kyc_level=KycLevel.tier_1,
        email_verified=True,
        is_phone_verified=True,
        pin_hash=hash_pin("1234"),
        is_active=True,
    )
    db_session.add(u)
    db_session.commit()
    db_session.refresh(u)
    return u


async def _session(store, user) -> tuple[str, str]:
    jti = uuid4().hex
    tok = create_refresh_token(
        subject=str(user.id), jti=jti, expires_in=timedelta(days=30)
    )
    await store.save(user_id=str(user.id), jti=jti, ttl_seconds=3600)
    return tok, jti


async def _refresh(c, tok):
    return await c.post("/api/v1/auth/refresh", json={"refresh_token": tok})


@pytest.mark.asyncio
async def test_setting_default_is_60s():
    assert settings.REFRESH_REUSE_GRACE_SECONDS == 60


@pytest.mark.asyncio
async def test_duplicate_refresh_within_window_returns_same_pair(ctx, db_session):
    c, store, _ = ctx
    user = _user(db_session)
    tok, _jti = await _session(store, user)

    first = await _refresh(c, tok)
    second = await _refresh(c, tok)

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert second.json()["data"] == first.json()["data"]
    new_jti = decode_token(first.json()["data"]["refresh_token"])["jti"]
    assert await store.is_valid(user_id=str(user.id), jti=new_jti)


@pytest.mark.asyncio
async def test_concurrent_refresh_returns_one_pair_and_one_live_jti(ctx, db_session):
    c, store, fake = ctx
    user = _user(db_session)
    tok, _ = await _session(store, user)

    r1, r2 = await asyncio.gather(_refresh(c, tok), _refresh(c, tok))

    assert r1.status_code == r2.status_code == 200
    assert r1.json()["data"]["refresh_token"] == r2.json()["data"]["refresh_token"]
    live = [k async for k in fake.scan_iter(match=f"refresh:{user.id}:*")]
    assert len(live) == 1


@pytest.mark.asyncio
async def test_replay_after_window_revokes_all(ctx, db_session):
    c, store, fake = ctx
    user = _user(db_session)
    tok, jti = await _session(store, user)
    other_jti = uuid4().hex
    await store.save(user_id=str(user.id), jti=other_jti, ttl_seconds=3600)

    assert (await _refresh(c, tok)).status_code == 200
    await fake.delete(f"refresh_grace:{user.id}:{jti}")  # window elapsed

    bad = await _refresh(c, tok)
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "INVALID_TOKEN"
    assert await store.is_valid(user_id=str(user.id), jti=other_jti) is False


@pytest.mark.asyncio
async def test_replay_after_window_also_revokes_outstanding_access_tokens(ctx, db_session):
    """Replay detection must kill the access tokens too (up to their TTL they
    would otherwise still pass the gate): it stamps tokens_revoked_at."""
    from app.core.security import create_access_token, token_issued_at_or_before

    c, store, fake = ctx
    user = _user(db_session)
    assert user.tokens_revoked_at is None
    old_access = decode_token(create_access_token(subject=str(user.id)))
    tok, jti = await _session(store, user)
    assert (await _refresh(c, tok)).status_code == 200
    await fake.delete(f"refresh_grace:{user.id}:{jti}")  # window elapsed

    assert (await _refresh(c, tok)).status_code == 401

    db_session.expire_all()
    db_session.refresh(user)
    assert user.tokens_revoked_at is not None
    assert token_issued_at_or_before(old_access, user.tokens_revoked_at)


@pytest.mark.asyncio
async def test_stale_token_from_before_a_legit_revoke_is_not_a_replay(ctx, db_session):
    """A refresh token minted before the user's last log-out-everywhere (password
    reset, PIN change) is simply dead. It must be refused WITHOUT stamping again:
    a second stamp would kill the session the user opened after the reset."""
    from datetime import UTC, datetime, timedelta

    c, store, fake = ctx
    user = _user(db_session)
    stale_tok, _ = await _session(store, user)
    await store.revoke_all(user_id=str(user.id))  # the reset cleared the keyspace
    revoked_at = datetime.now(UTC) + timedelta(seconds=2)
    user.tokens_revoked_at = revoked_at
    db_session.commit()
    fresh_tok, fresh_jti = await _session(store, user)  # the post-reset session

    bad = await _refresh(c, stale_tok)

    assert bad.status_code == 401
    db_session.expire_all()
    db_session.refresh(user)
    assert user.tokens_revoked_at.replace(tzinfo=UTC) == revoked_at  # not re-stamped
    assert await store.is_valid(user_id=str(user.id), jti=fresh_jti)  # not nuked


@pytest.mark.asyncio
async def test_replay_clears_the_refresh_keyspace_even_if_the_stamp_fails(
    ctx, db_session, monkeypatch
):
    from sqlalchemy.exc import SQLAlchemyError

    from app.services import auth_service

    c, store, fake = ctx
    user = _user(db_session)
    tok, jti = await _session(store, user)
    other_jti = uuid4().hex
    await store.save(user_id=str(user.id), jti=other_jti, ttl_seconds=3600)
    assert (await _refresh(c, tok)).status_code == 200
    await fake.delete(f"refresh_grace:{user.id}:{jti}")  # window elapsed

    def boom(db, user_id):
        raise SQLAlchemyError("db down")

    monkeypatch.setattr(auth_service, "stamp_tokens_revoked", boom)
    try:
        await _refresh(c, tok)
    except SQLAlchemyError:
        pass  # surfaces as an error; what matters is the keyspace below

    assert await store.is_valid(user_id=str(user.id), jti=other_jti) is False


@pytest.mark.asyncio
async def test_grace_entry_has_configured_ttl(ctx, db_session):
    c, store, fake = ctx
    user = _user(db_session)
    tok, jti = await _session(store, user)
    assert (await _refresh(c, tok)).status_code == 200
    ttl = await fake.ttl(f"refresh_grace:{user.id}:{jti}")
    assert 0 < ttl <= settings.REFRESH_REUSE_GRACE_SECONDS


@pytest.mark.asyncio
async def test_replay_after_revoke_all_is_invalid(ctx, db_session):
    c, store, fake = ctx
    user = _user(db_session)
    tok, jti = await _session(store, user)
    assert (await _refresh(c, tok)).status_code == 200

    await store.revoke_all(user_id=str(user.id))
    assert await fake.exists(f"refresh_grace:{user.id}:{jti}") == 0

    bad = await _refresh(c, tok)
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "INVALID_TOKEN"


@pytest.mark.asyncio
async def test_grace_replay_rejected_when_tokens_revoked_at_is_set(ctx, db_session):
    """Even if a grace key survived (e.g. a path that stamps
    tokens_revoked_at without revoke_all), the replay must not succeed."""
    c, store, _ = ctx
    user = _user(db_session)
    tok, _ = await _session(store, user)
    assert (await _refresh(c, tok)).status_code == 200

    user.tokens_revoked_at = datetime.now(UTC) + timedelta(seconds=5)
    db_session.commit()

    bad = await _refresh(c, tok)
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "INVALID_TOKEN"


@pytest.mark.asyncio
async def test_grace_replay_rejected_when_cached_pair_was_superseded(ctx, db_session):
    """Cached refresh already rotated again (or logged out): never hand out a
    dead refresh token; fall through to normal replay handling."""
    c, store, _ = ctx
    user = _user(db_session)
    tok, _ = await _session(store, user)
    first = await _refresh(c, tok)
    new_jti = decode_token(first.json()["data"]["refresh_token"])["jti"]
    await store.revoke(user_id=str(user.id), jti=new_jti)

    bad = await _refresh(c, tok)
    assert bad.status_code == 401


@pytest.mark.asyncio
async def test_failure_after_mint_does_not_burn_old_token(ctx, db_session):
    """If persisting the new pair fails, the old jti must still be usable."""
    c, store, fake = ctx
    user = _user(db_session)
    tok, jti = await _session(store, user)

    real_save = store.save
    calls = {"n": 0}

    async def flaky_save(**kw):
        calls["n"] += 1
        raise RuntimeError("redis down")

    store.save = flaky_save  # type: ignore[method-assign]
    app.dependency_overrides[get_token_store] = lambda: store
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c2:
        r = await _refresh(c2, tok)
    assert r.status_code == 500
    assert calls["n"] == 1

    store.save = real_save  # type: ignore[method-assign]
    assert await store.is_valid(user_id=str(user.id), jti=jti) is True
    ok = await _refresh(c, tok)
    assert ok.status_code == 200


# --- /auth/pin-login ---------------------------------------------------------

async def _pin_login(c, tok, pin="1234"):
    return await c.post(
        "/api/v1/auth/pin-login", json={"refresh_token": tok, "pin": pin}
    )


@pytest.mark.asyncio
async def test_pin_login_replay_within_window_returns_same_pair(ctx, db_session):
    c, store, _ = ctx
    user = _user(db_session)
    tok, _ = await _session(store, user)

    first = await _pin_login(c, tok)
    second = await _pin_login(c, tok)

    assert first.status_code == second.status_code == 200
    assert second.json()["data"]["tokens"] == first.json()["data"]["tokens"]


@pytest.mark.asyncio
async def test_pin_login_grace_replay_still_verifies_pin_and_counts_attempts(
    ctx, db_session,
):
    c, store, fake = ctx
    user = _user(db_session)
    tok, _ = await _session(store, user)
    assert (await _pin_login(c, tok)).status_code == 200

    bad = await _pin_login(c, tok, pin="9999")
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "INVALID_PIN"
    attempts = await fake.get(f"pin_attempts:{user.id}")
    assert attempts is not None and int(attempts) >= 1


@pytest.mark.asyncio
async def test_pin_login_replay_after_window_revokes_all(ctx, db_session):
    c, store, fake = ctx
    user = _user(db_session)
    tok, jti = await _session(store, user)
    assert (await _pin_login(c, tok)).status_code == 200
    await fake.delete(f"refresh_grace:{user.id}:{jti}")

    bad = await _pin_login(c, tok)
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "INVALID_TOKEN"


@pytest.mark.asyncio
async def test_pin_login_grace_replay_after_revoke_all_is_invalid(ctx, db_session):
    c, store, _ = ctx
    user = _user(db_session)
    tok, _ = await _session(store, user)
    assert (await _pin_login(c, tok)).status_code == 200
    await store.revoke_all(user_id=str(user.id))

    bad = await _pin_login(c, tok)
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "INVALID_TOKEN"


@pytest.mark.asyncio
async def test_pin_login_failure_after_mint_does_not_burn_old_token(ctx, db_session):
    c, store, _ = ctx
    user = _user(db_session)
    tok, jti = await _session(store, user)

    real_save = store.save

    async def flaky_save(**kw):
        raise RuntimeError("redis down")

    store.save = flaky_save  # type: ignore[method-assign]
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c2:
        r = await _pin_login(c2, tok)
    assert r.status_code == 500
    store.save = real_save  # type: ignore[method-assign]
    assert await store.is_valid(user_id=str(user.id), jti=jti) is True
    assert (await _pin_login(c, tok)).status_code == 200
