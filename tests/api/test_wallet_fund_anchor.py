"""L2: no card top up for Anchor wallets (POST /wallet/fund, GET /wallet)."""

from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport

from app.db.models._enums import WalletProvider
from app.main import app
from app.api.deps import (
    get_db,
    get_redis,
    get_token_store,
    get_email_provider,
    reset_fake_sms,
    reset_fake_email,
    reset_fake_paystack,
)
from app.integrations.email.fake import FakeEmailClient
from app.core.limiter import limiter
from fakeredis.aioredis import FakeRedis
from app.services.token_store import RedisTokenStore

import tests.e2e.test_auth_full_flows as _e2e_mod
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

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

    def _get_email():
        return _test_email_client

    async def _get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = _get_token_store
    app.dependency_overrides[get_email_provider] = _get_email
    app.dependency_overrides[get_redis] = _get_redis
    reset_fake_sms()
    reset_fake_email()
    reset_fake_paystack()
    _test_email_client.sent.clear()

    # Patch the e2e module's email client so _seed_logged_in_user reads our emails
    _orig = _e2e_mod._e2e_email_client
    _e2e_mod._e2e_email_client = _test_email_client

    limiter.enabled = False
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    limiter.enabled = True

    _e2e_mod._e2e_email_client = _orig
    await fake_redis.aclose()
    app.dependency_overrides.clear()


async def _pin_token(client, headers) -> str:
    r = await client.post("/api/v1/auth/pin/verify", json={"pin": "8527"}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["data"]["pin_token"]


def _set_provider(db, email, provider):
    from app.db.models.user import User
    from app.db.models.wallet import Wallet

    user = db.query(User).filter(User.email == email).one()
    w = db.query(Wallet).filter(Wallet.user_id == user.id).first()
    if w is None:
        w = Wallet(user_id=user.id, balance=Decimal("0.00"), balance_cap=Decimal("50000.00"))
        db.add(w)
    w.provider = provider
    db.commit()
    return user


def _fund_headers(headers, pin_token, key=None):
    return {**headers, "X-Pin-Token": pin_token, "Idempotency-Key": key or str(uuid4())}


@pytest.mark.asyncio
async def test_fund_anchor_wallet_409_no_paystack_call_no_tx(client, db_session):
    from app.api.deps import _fake_paystack_singleton as fps
    from app.db.models.payment import Payment
    from app.db.models.transaction import Transaction

    _, headers = await _seed_logged_in_user(client)
    pin_token = await _pin_token(client, headers)
    _set_provider(db_session, "e@e.co", WalletProvider.anchor)
    before = len(fps.initialized)

    r = await client.post(
        "/api/v1/wallet/fund",
        json={"amount": "5000.00"},
        headers=_fund_headers(headers, pin_token),
    )
    assert r.status_code == 409, r.text
    err = r.json()["error"]
    assert err["code"] == "CARD_FUNDING_UNAVAILABLE"
    assert err["message"] == (
        "Card top up is not available on your account. Add money by bank "
        "transfer to your Timpbills account number."
    )
    assert len(fps.initialized) == before
    assert db_session.query(Transaction).count() == 0
    assert db_session.query(Payment).count() == 0


@pytest.mark.asyncio
async def test_fund_anchor_refused_before_idempotency_slot(client, db_session):
    """The 409 consumes no idempotency slot: the same key works once the
    wallet is a Paystack one again."""
    _, headers = await _seed_logged_in_user(client)
    pin_token = await _pin_token(client, headers)
    _set_provider(db_session, "e@e.co", WalletProvider.anchor)
    key = str(uuid4())
    r = await client.post(
        "/api/v1/wallet/fund",
        json={"amount": "5000.00"},
        headers=_fund_headers(headers, pin_token, key),
    )
    assert r.status_code == 409
    _set_provider(db_session, "e@e.co", WalletProvider.paystack)
    r = await client.post(
        "/api/v1/wallet/fund",
        json={"amount": "5000.00"},
        headers=_fund_headers(headers, pin_token, key),
    )
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_fund_paystack_wallet_unchanged(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    pin_token = await _pin_token(client, headers)
    _set_provider(db_session, "e@e.co", WalletProvider.paystack)
    r = await client.post(
        "/api/v1/wallet/fund",
        json={"amount": "5000.00"},
        headers=_fund_headers(headers, pin_token),
    )
    assert r.status_code == 200, r.text
    assert "authorization_url" in r.json()["data"]


@pytest.mark.asyncio
async def test_get_wallet_reports_provider_and_card_flag(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get("/api/v1/wallet", headers=headers)
    data = r.json()["data"]
    assert data["provider"] == "paystack"
    assert data["card_funding_enabled"] is True

    _set_provider(db_session, "e@e.co", WalletProvider.anchor)
    r = await client.get("/api/v1/wallet", headers=headers)
    data = r.json()["data"]
    assert data["provider"] == "anchor"
    assert data["card_funding_enabled"] is False
    assert data["balance"] == "0.00"
