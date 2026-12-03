"""API: gift card purchase from an Anchor wallet."""

from decimal import Decimal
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
    reset_fake_paystack,
    reset_fake_push,
    reset_fake_sms,
    reset_fake_vtpass,
)
from app.core.config import settings
from app.core.limiter import limiter
from app.db.models._enums import TransactionType, WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.app_setting import AppSetting
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.anchor.factory import get_fake_anchor, reset_fake_anchor
from app.integrations.email.fake import FakeEmailClient
from app.integrations.sogo.factory import get_fake_sogo, reset_fake_sogo
from app.main import app
from app.services.token_store import RedisTokenStore

import tests.e2e.test_auth_full_flows as _e2e_mod
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

_test_email_client = FakeEmailClient()
URL = "/api/v1/bills/gift-cards"
DEP = "dep-acct-gc-1"
MASTER = "master-acct-gc-1"


@pytest_asyncio.fixture
async def client(db_session, monkeypatch):
    def _get_db():
        yield db_session

    fake_redis = FakeRedis(decode_responses=True)

    async def _get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = lambda: RedisTokenStore(redis=fake_redis)
    app.dependency_overrides[get_email_provider] = lambda: _test_email_client
    app.dependency_overrides[get_redis] = _get_redis
    for fn in (
        reset_fake_sms,
        reset_fake_email,
        reset_fake_paystack,
        reset_fake_vtpass,
        reset_fake_push,
        reset_fake_sogo,
        reset_fake_anchor,
    ):
        fn()
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    monkeypatch.setattr(settings, "BILL_GIFT_CARDS_ENABLED", True)
    monkeypatch.setattr(settings, "GIFT_CARD_ALLOWED_COUNTRIES", "")
    monkeypatch.setattr(settings, "GIFT_CARD_ALLOWED_PRODUCT_IDS", "")
    monkeypatch.setattr(settings, "GIFT_CARD_MARKUP_PERCENT", Decimal("0"))
    monkeypatch.setattr(settings, "GIFT_CARD_MIN_ACCOUNT_AGE_HOURS", 0)
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)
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


async def _pin_token(client, headers) -> str:
    r = await client.post("/api/v1/auth/pin/verify", json={"pin": "8527"}, headers=headers)
    return r.json()["data"]["pin_token"]


def _anchor_user(db) -> User:
    user = db.query(User).filter(User.email == "e@e.co").one()
    db.add(
        Wallet(
            user_id=user.id,
            balance=Decimal("100000.00"),
            balance_cap=Decimal("300000.00"),
            provider=WalletProvider.anchor,
        )
    )
    db.add(
        AnchorAccount(
            user_id=user.id,
            status=AnchorAccountStatus.active,
            deposit_account_id=DEP,
            account_number="5500000002",
        )
    )
    db.commit()
    fake = get_fake_anchor()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(DEP, 10_000_000)
    fake.set_balance(MASTER, 10_000_000)
    return user


def _body() -> dict:
    return {
        "product_id": 18270,
        "country_code": "US",
        "amount": "25.00",
        "quantity": 1,
        "expected_amount": "40850.00",
    }


def _hdrs(headers, pin) -> dict:
    return {**headers, "X-Pin-Token": pin, "Idempotency-Key": str(uuid4())}


@pytest.mark.asyncio
async def test_gift_card_anchor_debit_before_sogo(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _anchor_user(db_session)
    pin = await _pin_token(client, headers)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "processing"
    assert get_fake_anchor()._balances[DEP] == 10_000_000 - 4_085_000
    assert len(get_fake_sogo().buy_calls) == 1
    tx = db_session.query(Transaction).filter_by(type=TransactionType.gift_card).one()
    assert tx.meta["paid_from"] == "anchor"


@pytest.mark.asyncio
async def test_gift_card_kill_switch_503_sogo_never_called(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _anchor_user(db_session)
    db_session.add(AppSetting(key="anchor_money_out_enabled", value="false"))
    db_session.commit()
    pin = await _pin_token(client, headers)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 503
    err = r.json()["error"]
    assert err["code"] == "PAYMENTS_UNAVAILABLE"
    assert (
        err["message"]
        == "Payments are paused for a moment. No money left your account. Please try again shortly."
    )
    assert get_fake_sogo().buy_calls == []
    assert db_session.query(Transaction).count() == 0


@pytest.mark.asyncio
async def test_gift_card_frozen_403(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _anchor_user(db_session)
    get_fake_anchor().freeze(DEP)
    pin = await _pin_token(client, headers)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "ACCOUNT_FROZEN"
    assert get_fake_sogo().buy_calls == []
