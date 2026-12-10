"""API: /cards eligibility, create (202, fee once per Idempotency-Key), ownership."""

import json
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

import tests.e2e.test_auth_full_flows as _e2e_mod
from app.api.deps import (
    get_db,
    get_email_provider,
    get_redis,
    get_token_store,
    reset_fake_email,
    reset_fake_paystack,
    reset_fake_sms,
    reset_fake_vtpass,
)
from app.core.config import settings
from app.core.limiter import limiter
from app.db.models._enums import TransactionType, WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.app_setting import AppSetting
from app.db.models.card import Card
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.integrations.anchor.factory import get_fake_anchor, reset_fake_anchor
from app.integrations.email.fake import FakeEmailClient
from app.main import app
from app.services import card_service as cs
from app.services.token_store import RedisTokenStore
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

_email = FakeEmailClient()
DEP = "dep-card-api-1"
MASTER = "master-card-api-1"
URL = "/api/v1/cards"
# Card data must never appear in any /cards response.
FORBIDDEN_KEYS = {
    "pan",
    "card_number",
    "number",
    "cvv",
    "cvc",
    "expiry",
    "expiry_month",
    "expiry_year",
    "pin",
    "reveal_token",
    "token",
}


@pytest_asyncio.fixture
async def client(db_session, monkeypatch):
    def _get_db():
        yield db_session

    fake_redis = FakeRedis(decode_responses=True)

    async def _get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = lambda: RedisTokenStore(redis=fake_redis)
    app.dependency_overrides[get_email_provider] = lambda: _email
    app.dependency_overrides[get_redis] = _get_redis
    reset_fake_sms()
    reset_fake_email()
    reset_fake_paystack()
    reset_fake_vtpass()
    reset_fake_anchor()
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    monkeypatch.setattr(settings, "ANCHOR_CARD_PRODUCT_NAME", "NAIRA_VIRTUAL_TEST")
    monkeypatch.setattr(cs, "_notify", lambda *a, **k: None)
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)
    orig = _e2e_mod._e2e_email_client
    _e2e_mod._e2e_email_client = _email
    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    limiter.enabled = True
    _e2e_mod._e2e_email_client = orig
    await fake_redis.aclose()
    app.dependency_overrides.clear()


def _enable(db):
    db.add(AppSetting(key="cards_enabled", value="true"))
    db.commit()


def _anchor_user(db, email="e@e.co", *, dep=DEP, tier=KycLevel.tier_2, balance="5000.00"):
    user = db.query(User).filter(User.email == email).one()
    user.kyc_level = tier
    db.add(
        Wallet(
            user_id=user.id,
            balance=Decimal(balance),
            balance_cap=Decimal("500000.00"),
            provider=WalletProvider.anchor,
        )
    )
    db.add(
        AnchorAccount(
            user_id=user.id,
            status=AnchorAccountStatus.active,
            customer_id=f"cst-{dep}",
            deposit_account_id=dep,
            account_number=f"55{abs(hash(dep)) % 10**8:08d}",
        )
    )
    db.commit()
    fake = get_fake_anchor()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(dep, int(Decimal(balance) * 100))
    fake.set_balance(MASTER, 10_000_000)
    return user


async def _pin(client, headers) -> str:
    r = await client.post("/api/v1/auth/pin/verify", json={"pin": "8527"}, headers=headers)
    return r.json()["data"]["pin_token"]


def _no_card_data(body):
    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                assert k.lower() not in FORBIDDEN_KEYS, k
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(body)
    # A full 16 digit card number must never appear in any string either.
    assert "506099" not in json.dumps(body).replace("506099******", "")


@pytest.mark.asyncio
async def test_flag_off_is_403_feature_disabled(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _anchor_user(db_session)
    r = await client.get(URL, headers=headers)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "FEATURE_DISABLED"


@pytest.mark.asyncio
async def test_get_eligibility_before_card(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _anchor_user(db_session)
    _enable(db_session)
    r = await client.get(URL, headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["eligible"] is True and data["reasons"] == []
    assert data["fee"] == "1000.00" and data["card"] is None


@pytest.mark.asyncio
async def test_get_eligibility_tier_1(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _anchor_user(db_session, tier=KycLevel.tier_1)
    _enable(db_session)
    data = (await client.get(URL, headers=headers)).json()["data"]
    assert data["eligible"] is False and data["reasons"] == ["tier"]


@pytest.mark.asyncio
async def test_create_is_202_and_idempotent(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    user = _anchor_user(db_session)
    _enable(db_session)
    pin = await _pin(client, headers)
    h = {**headers, "X-Pin-Token": pin, "Idempotency-Key": str(uuid4())}
    r1 = await client.post(URL, headers=h)
    assert r1.status_code == 202, r1.text
    card = r1.json()["data"]
    assert card["status"] == "active" and len(card["last4"]) == 4
    _no_card_data(r1.json())
    r2 = await client.post(URL, headers=h)  # same key: same answer, no second fee
    assert r2.status_code == 202 and r2.json()["data"]["id"] == card["id"]
    assert (
        db_session.query(Transaction)
        .filter_by(user_id=user.id, type=TransactionType.card_fee)
        .count()
        == 1
    )
    # A new key while a card is live: 409.
    r3 = await client.post(URL, headers={**h, "Idempotency-Key": str(uuid4())})
    assert r3.status_code == 409 and r3.json()["error"]["code"] == "CARD_EXISTS"


@pytest.mark.asyncio
async def test_create_needs_pin_token_and_key(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _anchor_user(db_session)
    _enable(db_session)
    r = await client.post(URL, headers={**headers, "Idempotency-Key": str(uuid4())})
    assert r.status_code in (401, 403)
    pin = await _pin(client, headers)
    r = await client.post(URL, headers={**headers, "X-Pin-Token": pin})
    assert r.status_code in (400, 422)
    assert db_session.query(Card).count() == 0


@pytest.mark.asyncio
async def test_other_users_card_is_404(client, db_session):
    _, h1 = await _seed_logged_in_user(client)
    _anchor_user(db_session)
    _enable(db_session)
    pin = await _pin(client, h1)
    r = await client.post(URL, headers={**h1, "X-Pin-Token": pin, "Idempotency-Key": str(uuid4())})
    card_id = r.json()["data"]["id"]
    assert (await client.get(f"{URL}/{card_id}", headers=h1)).status_code == 200

    _, h2 = await _seed_logged_in_user(client, email="f@f.co", phone="+2348000010002")
    _anchor_user(db_session, "f@f.co", dep="dep-card-api-2")
    r = await client.get(f"{URL}/{card_id}", headers=h2)
    assert r.status_code == 404 and r.json()["error"]["code"] == "CARD_NOT_FOUND"


@pytest.mark.asyncio
async def test_card_view_has_no_card_data(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _anchor_user(db_session)
    _enable(db_session)
    pin = await _pin(client, headers)
    await client.post(URL, headers={**headers, "X-Pin-Token": pin, "Idempotency-Key": str(uuid4())})
    body = (await client.get(URL, headers=headers)).json()
    _no_card_data(body)
    card = body["data"]["card"]
    assert card["masked_pan"].startswith("506099******")
    assert card["balance"] == "0.00" and card["monthly_funding_left"] == "200000.00"
