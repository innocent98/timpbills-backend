"""API: Anchor purchase errors and exact copy on /bills/airtime."""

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
    reset_fake_sms,
    reset_fake_vtpass,
)
from app.core.config import settings
from app.core.limiter import limiter
from app.db.models._enums import TransactionStatus, WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.app_setting import AppSetting
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.anchor.factory import get_fake_anchor, reset_fake_anchor
from app.integrations.email.fake import FakeEmailClient
from app.main import app
from app.services.token_store import RedisTokenStore

import tests.e2e.test_auth_full_flows as _e2e_mod
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

_test_email_client = FakeEmailClient()
DEP = "dep-acct-api-1"
MASTER = "master-acct-api-1"
URL = "/api/v1/bills/airtime"

PAUSED = "Payments are paused for a moment. No money left your account. Please try again shortly."
FROZEN = "Your account is on hold. Please contact support."
DECLINED = "This payment could not go through. No money left your account."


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
    reset_fake_sms()
    reset_fake_email()
    reset_fake_paystack()
    reset_fake_vtpass()
    reset_fake_anchor()
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)
    _test_email_client.sent.clear()
    _orig = _e2e_mod._e2e_email_client
    _e2e_mod._e2e_email_client = _test_email_client
    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        c.fake_redis = fake_redis
        yield c
    limiter.enabled = True
    _e2e_mod._e2e_email_client = _orig
    await fake_redis.aclose()
    app.dependency_overrides.clear()


async def _pin_token(client, headers) -> str:
    r = await client.post("/api/v1/auth/pin/verify", json={"pin": "8527"}, headers=headers)
    return r.json()["data"]["pin_token"]


def _anchor_user(db, *, balance="5000.00") -> User:
    user = db.query(User).filter(User.email == "e@e.co").one()
    db.add(
        Wallet(
            user_id=user.id,
            balance=Decimal(balance),
            balance_cap=Decimal("300000.00"),
            provider=WalletProvider.anchor,
        )
    )
    db.add(
        AnchorAccount(
            user_id=user.id,
            status=AnchorAccountStatus.active,
            deposit_account_id=DEP,
            account_number="5500000001",
        )
    )
    db.commit()
    fake = get_fake_anchor()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(DEP, 500_000)
    fake.set_balance(MASTER, 10_000_000)
    return user


async def _buy(client, headers, pin):
    return await client.post(
        URL,
        json={"network": "MTN", "phone": "08012345678", "amount": "500.00"},
        headers={**headers, "X-Pin-Token": pin, "Idempotency-Key": str(uuid4())},
    )


@pytest.mark.asyncio
async def test_anchor_purchase_success_through_api(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _anchor_user(db_session)
    pin = await _pin_token(client, headers)
    r = await _buy(client, headers, pin)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "success"
    assert get_fake_anchor()._balances[DEP] == 450_000
    tx = db_session.query(Transaction).one()
    assert tx.meta["paid_from"] == "anchor"


@pytest.mark.asyncio
async def test_kill_switch_returns_503_no_tx(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _anchor_user(db_session)
    db_session.add(AppSetting(key="anchor_money_out_enabled", value="false"))
    db_session.commit()
    pin = await _pin_token(client, headers)
    r = await _buy(client, headers, pin)
    assert r.status_code == 503
    err = r.json()["error"]
    assert err["code"] == "PAYMENTS_UNAVAILABLE" and err["message"] == PAUSED
    assert db_session.query(Transaction).count() == 0
    assert db_session.query(AnchorBookTransfer).count() == 0


@pytest.mark.asyncio
async def test_frozen_account_returns_403(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _anchor_user(db_session)
    get_fake_anchor().freeze(DEP)
    pin = await _pin_token(client, headers)
    r = await _buy(client, headers, pin)
    assert r.status_code == 403
    err = r.json()["error"]
    assert err["code"] == "ACCOUNT_FROZEN" and err["message"] == FROZEN
    db_session.expire_all()
    assert db_session.query(Transaction).one().status == TransactionStatus.failed


@pytest.mark.asyncio
async def test_declined_returns_422(client, db_session, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    _anchor_user(db_session)
    import app.services.anchor_money_service as ams
    from app.integrations.anchor.schemas import TransferResult

    async def _declined(*a, **k):
        return TransferResult(
            id="tr-x",
            status="FAILED",
            failure_reason="SOME_LIMIT",
            reference=k["base_reference"] + "-a1",
            attempt=1,
            amount_kobo=k["amount_kobo"],
            kind="BOOK",
        )

    monkeypatch.setattr(ams, "send_book_transfer_safely", _declined)
    pin = await _pin_token(client, headers)
    r = await _buy(client, headers, pin)
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "PAYMENT_DECLINED" and err["message"] == DECLINED


@pytest.mark.asyncio
async def test_lock_busy_returns_409_tx_in_flight(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    user = _anchor_user(db_session)
    await client.fake_redis.set(f"anchor:money:{user.id}", "x", ex=90)
    pin = await _pin_token(client, headers)
    r = await _buy(client, headers, pin)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "TX_IN_FLIGHT"
    assert "reference" not in (r.json()["error"].get("details") or {})


@pytest.mark.asyncio
async def test_insufficient_mirror_keeps_existing_response(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _anchor_user(db_session, balance="100.00")
    pin = await _pin_token(client, headers)
    r = await _buy(client, headers, pin)
    assert r.status_code == 402
    assert r.json()["error"]["code"] == "INSUFFICIENT_BALANCE"
    assert get_fake_anchor()._transfers == {}
