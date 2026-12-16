"""GET /bills/services and the require_service_enabled dependency."""

from decimal import Decimal

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

from app.api.deps import (
    get_db,
    get_email_provider,
    get_redis,
    get_token_store,
    require_service_enabled,
    reset_fake_email,
    reset_fake_paystack,
    reset_fake_sms,
    reset_fake_vtpass,
)
from app.core.config import settings
from app.core.limiter import limiter
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.email.fake import FakeEmailClient
from app.main import app
from app.services.token_store import RedisTokenStore

import tests.e2e.test_auth_full_flows as _e2e_mod
from tests.api.test_bills_airtime import _fund_wallet_directly
from tests.e2e.test_auth_full_flows import _seed_logged_in_user


_test_email_client = FakeEmailClient()


@pytest_asyncio.fixture
async def client(db_session):
    def _get_db():
        yield db_session

    fake_redis = FakeRedis(decode_responses=True)

    async def _get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_redis] = _get_redis
    app.dependency_overrides[get_token_store] = lambda: RedisTokenStore(redis=fake_redis)
    app.dependency_overrides[get_email_provider] = lambda: _test_email_client
    reset_fake_sms()
    reset_fake_email()
    reset_fake_paystack()
    reset_fake_vtpass()
    _test_email_client.sent.clear()
    _orig = _e2e_mod._e2e_email_client
    _e2e_mod._e2e_email_client = _test_email_client
    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    limiter.enabled = True
    _e2e_mod._e2e_email_client = _orig
    await fake_redis.aclose()
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _flags_off(monkeypatch):
    for flag in (
        "BILL_SHOWMAX_ENABLED",
        "BILL_WAEC_ENABLED",
        "BILL_JAMB_ENABLED",
        "BILL_INTL_AIRTIME_ENABLED",
        "BILL_GIFT_CARDS_ENABLED",
    ):
        monkeypatch.setattr(settings, flag, False)


@pytest.mark.asyncio
async def test_services_all_off_returns_empty_list(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get("/api/v1/bills/services", headers=headers)
    assert r.status_code == 200
    assert r.json()["data"] == {"enabled": []}


@pytest.mark.asyncio
async def test_services_one_on_returns_it(client, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    monkeypatch.setattr(settings, "BILL_WAEC_ENABLED", True)
    r = await client.get("/api/v1/bills/services", headers=headers)
    assert r.status_code == 200
    assert r.json()["data"] == {"enabled": ["waec"]}


@pytest.mark.asyncio
async def test_services_all_on_lists_every_id(client, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    for flag in (
        "BILL_SHOWMAX_ENABLED",
        "BILL_WAEC_ENABLED",
        "BILL_JAMB_ENABLED",
        "BILL_INTL_AIRTIME_ENABLED",
    ):
        monkeypatch.setattr(settings, flag, True)
    r = await client.get("/api/v1/bills/services", headers=headers)
    assert r.json()["data"]["enabled"] == [
        "showmax",
        "waec",
        "jamb",
        "international_airtime",
    ]


@pytest.mark.asyncio
async def test_services_lists_gift_card_when_flag_on(client, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    monkeypatch.setattr(settings, "BILL_GIFT_CARDS_ENABLED", True)
    r = await client.get("/api/v1/bills/services", headers=headers)
    assert r.status_code == 200
    assert "gift_card" in r.json()["data"]["enabled"]


@pytest.mark.asyncio
async def test_services_hides_gift_card_by_default(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get("/api/v1/bills/services", headers=headers)
    assert "gift_card" not in r.json()["data"]["enabled"]


@pytest.mark.asyncio
async def test_services_requires_auth(client):
    r = await client.get("/api/v1/bills/services")
    assert r.status_code in (401, 403)


@pytest.mark.asyncio
async def test_disabled_service_dep_raises_503_before_handler_debits(client, db_session):
    """The dep must short-circuit before the handler runs, so no debit."""
    _, headers = await _seed_logged_in_user(client)
    _fund_wallet_directly(db_session, amount=Decimal("5000.00"))
    called = {"n": 0}

    from fastapi import Depends

    async def _throwaway(user: User = Depends(require_service_enabled("jamb"))):
        called["n"] += 1
        wallet = db_session.query(Wallet).filter(Wallet.user_id == user.id).one()
        wallet.balance -= Decimal("100")
        db_session.commit()
        return {"ok": True}

    app.add_api_route("/api/v1/_test/svc-guard", _throwaway, methods=["POST"])
    try:
        r = await client.post("/api/v1/_test/svc-guard", headers=headers)
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
        assert r.json()["error"]["message"] == "This service is not available right now"
        assert called["n"] == 0
        db_session.expire_all()
        wallet = db_session.query(Wallet).one()
        assert wallet.balance == Decimal("5000.00")

        # Enabled: handler runs.
        settings.BILL_JAMB_ENABLED = True
        r = await client.post("/api/v1/_test/svc-guard", headers=headers)
        assert r.status_code == 200
        assert called["n"] == 1
    finally:
        app.router.routes = [
            rt for rt in app.router.routes if getattr(rt, "path", "") != "/api/v1/_test/svc-guard"
        ]
