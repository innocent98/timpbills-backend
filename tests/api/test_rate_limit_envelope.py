"""Rate limiting (session-resilience, backend F).

* 429 uses the standard error envelope (code RATE_LIMITED) so mobile can
  tell "slow down" apart from an auth failure.
* /auth/pin-login buckets by the refresh token's ``sub`` (fallback: IP), so
  carrier-NAT users do not share a quota and one user cannot burn another's.
* The forwarded-IP trust list in compose is a scoped network, never "*"
  (uvicorn takes the LEFTMOST X-Forwarded-For entry under "*", which a client
  can forge through nginx's $proxy_add_x_forwarded_for).
"""
from __future__ import annotations

import pathlib
from datetime import timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.api.deps import get_db, get_redis, get_token_store
from app.core.limiter import limiter, pin_login_key
from app.core.security import create_refresh_token
from app.main import app
from app.services.token_store import RedisTokenStore


@pytest_asyncio.fixture
async def make_client(db_session):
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
        c = AsyncClient(
            transport=ASGITransport(app=app, client=(ip, 1234)),
            base_url="http://test",
        )
        clients.append(c)
        return c

    yield _make
    for c in clients:
        await c.aclose()
    limiter.reset()
    await fake_redis.aclose()
    app.dependency_overrides.clear()


def _refresh_for(sub: str) -> str:
    return create_refresh_token(
        subject=sub, jti=uuid4().hex, expires_in=timedelta(days=1)
    )


async def _pin_login(c: AsyncClient, token: str):
    return await c.post(
        "/api/v1/auth/pin-login", json={"refresh_token": token, "pin": "1234"}
    )


@pytest.mark.asyncio
async def test_429_uses_standard_envelope(make_client):
    c = make_client()
    tok = _refresh_for(str(uuid4()))
    for _ in range(10):
        assert (await _pin_login(c, tok)).status_code != 429
    r = await _pin_login(c, tok)

    assert r.status_code == 429
    body = r.json()
    assert body["success"] is False
    assert body["data"] is None
    assert body["error"]["code"] == "RATE_LIMITED"
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    assert "request_id" in body
    retry = body["error"]["details"]["retry_after_seconds"]
    assert isinstance(retry, int) and 1 <= retry <= 60
    assert r.headers["retry-after"] == str(retry)


@pytest.mark.asyncio
async def test_pin_login_bucket_is_per_sub_not_per_ip(make_client):
    c = make_client("10.0.0.1")
    tok_a = _refresh_for(str(uuid4()))
    tok_b = _refresh_for(str(uuid4()))
    for _ in range(10):
        await _pin_login(c, tok_a)
    assert (await _pin_login(c, tok_a)).status_code == 429
    # Same IP, different user: untouched.
    assert (await _pin_login(c, tok_b)).status_code != 429


@pytest.mark.asyncio
async def test_pin_login_bucket_follows_sub_across_ips(make_client):
    tok = _refresh_for(str(uuid4()))
    c1 = make_client("10.0.0.1")
    for _ in range(10):
        await _pin_login(c1, tok)
    c2 = make_client("10.0.0.2")
    assert (await _pin_login(c2, tok)).status_code == 429


@pytest.mark.asyncio
async def test_pin_login_undecodable_token_falls_back_to_ip(make_client):
    c = make_client("10.0.0.9")
    for _ in range(10):
        await _pin_login(c, "not-a-jwt")
    assert (await _pin_login(c, "also-not-a-jwt")).status_code == 429
    assert (await _pin_login(make_client("10.0.0.10"), "x")).status_code != 429


@pytest.mark.asyncio
async def test_forged_token_with_victim_sub_does_not_consume_victim_bucket(make_client):
    from jose import jwt as jose_jwt

    victim = str(uuid4())
    forged = jose_jwt.encode(
        {"sub": victim, "typ": "refresh", "jti": "x"}, "attacker-key", algorithm="HS256"
    )
    unsigned_parts = forged.rsplit(".", 1)[0] + "."
    atk = make_client("10.6.6.6")
    for bad in (forged, unsigned_parts):
        for _ in range(12):
            await _pin_login(atk, bad)
    # Victim (genuine token, different IP) is unaffected.
    r = await _pin_login(make_client("10.0.0.5"), _refresh_for(victim))
    assert r.status_code != 429


@pytest.mark.asyncio
async def test_access_token_in_pin_login_does_not_use_sub_bucket(make_client):
    from app.core.security import create_access_token

    sub = str(uuid4())
    atk = make_client("10.7.7.7")
    for _ in range(12):
        await _pin_login(atk, create_access_token(subject=sub))
    assert (await _pin_login(make_client("10.0.0.6"), _refresh_for(sub))).status_code != 429


def test_pin_login_key_function():
    class _S:
        pass

    class _Req:
        client = type("C", (), {"host": "9.9.9.9"})()
        state = _S()
        headers: dict = {}
        scope: dict = {"client": ("9.9.9.9", 1)}

    r = _Req()
    assert pin_login_key(r) == "9.9.9.9"
    r.state.pin_login_sub = "abc"
    assert pin_login_key(r) == "pin-login:abc"


@pytest.mark.asyncio
async def test_forwarded_ips_trust_is_scoped_not_wildcard():
    root = pathlib.Path(__file__).resolve().parents[2]
    compose = (root / "docker-compose.prod.yml").read_text()
    dockerfile = (root / "Dockerfile").read_text()
    worker = "app.core.gunicorn_worker.TrustedProxyUvicornWorker"
    for text in (compose, dockerfile):
        assert "TRUSTED_PROXY_IPS" in text
        assert worker in text
        # gunicorn rejects CIDRs in its own FORWARDED_ALLOW_IPS (boot crash).
        assert "FORWARDED_ALLOW_IPS:" not in text
        assert "ENV FORWARDED_ALLOW_IPS" not in text
    assert "TRUSTED_PROXY_IPS: ${TRUSTED_PROXY_IPS:-127.0.0.1,::1,172.16.0.0/12}" in compose
    assert "forwarded-allow-ips" not in compose or "*" not in compose.split("forwarded-allow-ips")[1][:12]


@pytest.mark.asyncio
async def test_scoped_trust_ignores_client_forged_xff_prefix():
    """nginx appends the real peer; with a scoped trust list uvicorn takes the
    rightmost untrusted hop, so a forged leftmost entry is ignored."""
    seen: dict = {}

    async def inner(scope, receive, send):
        seen["client"] = scope["client"][0]

    mw = ProxyHeadersMiddleware(inner, trusted_hosts=["127.0.0.1", "::1", "172.16.0.0/12"])
    scope = {
        "type": "http",
        "client": ("172.18.0.1", 5555),  # docker bridge gateway (nginx via docker-proxy)
        "headers": [(b"x-forwarded-for", b"6.6.6.6, 203.0.113.7")],
    }
    await mw(scope, None, None)
    assert seen["client"] == "203.0.113.7"

    # A direct (non-proxy) peer cannot set XFF at all.
    seen.clear()
    scope = {
        "type": "http",
        "client": ("198.51.100.4", 1),
        "headers": [(b"x-forwarded-for", b"6.6.6.6")],
    }
    await mw(scope, None, None)
    assert seen["client"] == "198.51.100.4"


@pytest.mark.asyncio
async def test_pin_login_and_biometric_unlock_share_one_bucket(make_client):
    c = make_client()
    tok = _refresh_for(str(uuid4()))
    bio = {
        "refresh_token": tok,
        "device_id": "dev_aaaaaaaaaaaaaaaa",
        "nonce": "n",
        "signature": "s",
    }
    for i in range(10):
        if i % 2 == 0:
            r = await _pin_login(c, tok)
        else:
            r = await c.post("/api/v1/auth/biometric/unlock", json=bio)
        assert r.status_code != 429
    assert (await _pin_login(c, tok)).status_code == 429
    r = await c.post("/api/v1/auth/biometric/unlock", json=bio)
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "RATE_LIMITED"
    r = await c.post(
        "/api/v1/auth/biometric/unlock/challenge",
        json={"refresh_token": tok, "device_id": "dev_aaaaaaaaaaaaaaaa"},
    )
    assert r.status_code == 429
