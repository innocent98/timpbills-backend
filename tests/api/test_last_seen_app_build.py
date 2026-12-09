"""Authenticated requests record the caller's app build (finding h)."""

from uuid import uuid4

import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_db, get_redis
from app.core.limiter import limiter
from app.core.security import create_access_token, hash_password
from app.db.models.user import KycLevel, User
from app.main import app

ROUTE = "/api/v1/users/me/notification-preferences"


@pytest_asyncio.fixture
async def client(db_session):
    def _get_db():
        yield db_session

    fake_redis = FakeRedis(decode_responses=True)

    async def _get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_redis] = _get_redis
    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    limiter.enabled = True
    await fake_redis.aclose()
    app.dependency_overrides.clear()


def _auth(db_session):
    user = User(
        phone="+2348033333333",
        email="seen-api@example.com",
        full_name="Seen Api",
        password_hash=hash_password("Secret1!"),
        referral_code=f"SA{uuid4().hex[:5].upper()}",
        kyc_level=KycLevel.tier_1,
        email_verified=True,
        is_phone_verified=True,
        is_active=True,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    token = create_access_token(subject=str(user.id))
    return user, {"Authorization": f"Bearer {token}"}


async def test_authenticated_request_records_header_build(client, db_session):
    user, headers = _auth(db_session)
    headers |= {"X-App-Version": "1.2.8+11", "X-App-Platform": "android"}
    assert (await client.get(ROUTE, headers=headers)).status_code == 200
    db_session.refresh(user)
    assert user.last_seen_app_build == 11
    assert user.last_seen_app_platform == "android"
    assert user.last_seen_at is not None


async def test_old_build_without_header_records_null_build(client, db_session):
    user, headers = _auth(db_session)
    assert (await client.get(ROUTE, headers=headers)).status_code == 200
    db_session.refresh(user)
    assert user.last_seen_app_build is None
    assert user.last_seen_at is not None


async def test_unauthenticated_request_records_nothing(client, db_session):
    user, _ = _auth(db_session)
    resp = await client.get(ROUTE, headers={"X-App-Version": "1.2.8+11"})
    assert resp.status_code == 401
    db_session.refresh(user)
    assert user.last_seen_at is None


async def test_write_failure_never_fails_the_request(client, db_session, monkeypatch):
    from app.services import app_build_tracker

    user, headers = _auth(db_session)

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(app_build_tracker, "_write", boom)
    assert (await client.get(ROUTE, headers=headers)).status_code == 200
