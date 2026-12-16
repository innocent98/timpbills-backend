"""POST /auth/register: a failed OTP send is a retryable 503, and the retry resumes.

Route-level twin of tests/services/test_auth_service_register_otp_send.py:
checks the status codes and error envelope the mobile app sees.
"""

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_db, get_email_provider, get_redis, get_token_store
from app.core.limiter import limiter
from app.integrations.email.fake import FakeEmailClient
from app.main import app
from app.services.token_store import RedisTokenStore

_PW = "Aa1" + "b" * 6


class _FlakyEmail(FakeEmailClient):
    def __init__(self) -> None:
        super().__init__()
        self.fail_next = True

    async def send_otp(self, *, to: str, code: str) -> None:
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("email provider down")
        await super().send_otp(to=to, code=code)


@pytest_asyncio.fixture
async def flaky_client(db_session):
    email = _FlakyEmail()
    fake_redis = FakeRedis(decode_responses=True)

    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = lambda: RedisTokenStore(redis=fake_redis)
    app.dependency_overrides[get_redis] = lambda: fake_redis
    app.dependency_overrides[get_email_provider] = lambda: email

    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c, email
    limiter.enabled = True
    await fake_redis.aclose()
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_send_failure_is_503_then_retry_resumes(flaky_client):
    client, email = flaky_client
    body = {
        "phone": "08011113333",
        "email": "otpsend-api@example.com",
        "full_name": "Api Sender",
        "password": _PW,
    }

    r1 = await client.post("/api/v1/auth/register", json=body)
    assert r1.status_code == 503, r1.text
    err = r1.json()["error"]
    assert err["code"] == "OTP_SEND_FAILED"
    assert "-" not in err["message"]

    r2 = await client.post("/api/v1/auth/register", json=body)
    assert r2.status_code == 201, r2.text
    data = r2.json()["data"]
    assert data["next_action"] == "verify_email_and_phone"
    assert data["email_otp_sent"] is True
    assert len(email.sent) == 1


@pytest.mark.asyncio
async def test_resend_send_failure_is_503(flaky_client):
    client, email = flaky_client
    email.fail_next = False
    body = {
        "phone": "08011114444",
        "email": "otpsend-resend@example.com",
        "full_name": "Api Resender",
        "password": _PW,
    }
    assert (await client.post("/api/v1/auth/register", json=body)).status_code == 201

    email.fail_next = True
    r = await client.post("/api/v1/auth/email/resend", json={"email": body["email"]})
    assert r.status_code == 503, r.text
    assert r.json()["error"]["code"] == "OTP_SEND_FAILED"
