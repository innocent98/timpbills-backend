"""API tests for POST /bills/gift-cards (wallet purchase via Sogo). Money path."""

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
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.email.fake import FakeEmailClient
from app.integrations.sogo.factory import get_fake_sogo, reset_fake_sogo
from app.main import app
from app.services.gift_card_service import sogo_idempotency_key
from app.services.token_store import RedisTokenStore

import tests.e2e.test_auth_full_flows as _e2e_mod
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

_test_email_client = FakeEmailClient()
URL = "/api/v1/bills/gift-cards"


@pytest_asyncio.fixture
async def client(db_session):
    def _get_db():
        try:
            yield db_session
        finally:
            pass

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
    reset_fake_push()
    reset_fake_sogo()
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


@pytest.fixture(autouse=True)
def _gift_cards_on(monkeypatch):
    monkeypatch.setattr(settings, "BILL_GIFT_CARDS_ENABLED", True)
    monkeypatch.setattr(settings, "GIFT_CARD_ALLOWED_COUNTRIES", "")
    monkeypatch.setattr(settings, "GIFT_CARD_ALLOWED_PRODUCT_IDS", "")
    monkeypatch.setattr(settings, "GIFT_CARD_MARKUP_PERCENT", Decimal("0"))
    monkeypatch.setattr(settings, "GIFT_CARD_MIN_ACCOUNT_AGE_HOURS", 0)


async def _pin_token(client, headers) -> str:
    r = await client.post("/api/v1/auth/pin/verify", json={"pin": "8527"}, headers=headers)
    return r.json()["data"]["pin_token"]


def _fund(db, *, amount=Decimal("100000.00")) -> User:
    user = db.query(User).filter(User.email == "e@e.co").one()
    wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
    if wallet is None:
        wallet = Wallet(user_id=user.id, balance=amount, balance_cap=Decimal("200000.00"))
        db.add(wallet)
    else:
        wallet.balance = amount
        wallet.balance_cap = Decimal("200000.00")
    db.commit()
    return user


def _balance(db) -> Decimal:
    db.expire_all()
    user = db.query(User).filter(User.id.isnot(None)).first()
    return db.query(Wallet).filter(Wallet.user_id == user.id).one().balance


def _body(**over) -> dict:
    return {
        "product_id": 18270,
        "country_code": "US",
        "amount": "25.00",
        "quantity": 1,
        "expected_amount": "40850.00",
        **over,
    }


def _hdrs(headers, pin, key=None) -> dict:
    return {**headers, "X-Pin-Token": pin, "Idempotency-Key": key or str(uuid4())}


def _txs(db):
    db.expire_all()
    return db.query(Transaction).filter_by(type=TransactionType.gift_card).all()


@pytest.mark.asyncio
async def test_purchase_debits_and_stays_processing(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "processing"
    assert data["amount"] == "40850.00"
    assert data["quantity"] == 1
    (tx,) = _txs(db_session)
    assert data["reference"] == tx.reference
    assert tx.status is TransactionStatus.processing
    assert _balance(db_session) == Decimal("100000.00") - Decimal("40850.00")
    fake = get_fake_sogo()
    assert len(fake.buy_calls) == 1
    call = fake.buy_calls[0]
    assert call["expected_amount_ngn"] == tx.amount - tx.fee
    assert call["idempotency_key"] == sogo_idempotency_key(tx.reference)
    assert tx.meta["sogo_reference"].startswith("SBXGC")
    assert tx.meta["sogo_acknowledged"] is True
    assert tx.meta["sogo_status"] == "processing"
    assert tx.meta["sogo_idempotency_key"] == sogo_idempotency_key(tx.reference)
    assert tx.meta["service_id"] == "gift_card"
    assert tx.meta["provider"] == "sogo"
    assert tx.meta["country_name"] == "United States"
    assert tx.meta["face_amount"] == "25.00"
    assert tx.meta["quantity"] == 1
    assert tx.meta["currency"] == "USD"
    assert tx.meta["brand"] == "Amazon"
    assert tx.meta["product_id"] == 18270
    assert tx.meta["unit_price_ngn"] == "40850.00"
    assert tx.meta["redeem_instructions"] == "Redeem at amazon.com/redeem"
    assert "logo_url" in tx.meta


@pytest.mark.asyncio
async def test_purchase_markup_fee_recorded(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "GIFT_CARD_MARKUP_PERCENT", Decimal("2"))
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    r = await client.post(URL, json=_body(expected_amount="41667.00"), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    (tx,) = _txs(db_session)
    assert tx.fee == Decimal("817.00")
    assert tx.amount == Decimal("41667.00")
    assert get_fake_sogo().buy_calls[0]["expected_amount_ngn"] == Decimal("40850.00")


@pytest.mark.asyncio
async def test_purchase_price_changed_no_tx(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    r = await client.post(URL, json=_body(expected_amount="40000.00"), headers=_hdrs(headers, pin))
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "PRICE_CHANGED"
    assert err["details"]["current_amount"] == "40850.00"
    assert _txs(db_session) == []
    assert get_fake_sogo().buy_calls == []


@pytest.mark.asyncio
async def test_purchase_requires_pin_token(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    r = await client.post(URL, json=_body(), headers={**headers, "Idempotency-Key": str(uuid4())})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "PIN_TOKEN_REQUIRED"


@pytest.mark.asyncio
async def test_purchase_insufficient_balance_no_sogo_call(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session, amount=Decimal("1000.00"))
    pin = await _pin_token(client, headers)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 402
    assert r.json()["error"]["code"] == "INSUFFICIENT_BALANCE"
    assert get_fake_sogo().buy_calls == []
    assert _balance(db_session) == Decimal("1000.00")


@pytest.mark.asyncio
async def test_purchase_permanent_error_refunds(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session, amount=Decimal("50000.00"))
    pin = await _pin_token(client, headers)
    # The key is derived from the reference, which is unknown up front, so
    # fail every buy through the fake's hook.
    fake = get_fake_sogo()
    real_buy = fake.buy

    async def _buy(**kw):
        fake.will_fail_buy(kw["idempotency_key"], "insufficient_funds")
        return await real_buy(**kw)

    fake.buy = _buy
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "failed"
    (tx,) = _txs(db_session)
    assert tx.status is TransactionStatus.failed
    refunds = db_session.query(Transaction).filter_by(type=TransactionType.refund).all()
    assert len(refunds) == 1
    assert refunds[0].amount == tx.amount
    assert _balance(db_session) == Decimal("50000.00")


@pytest.mark.asyncio
async def test_purchase_timeout_holds(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = get_fake_sogo()
    real_buy = fake.buy

    async def _buy(**kw):
        fake.will_timeout_buy(kw["idempotency_key"])
        return await real_buy(**kw)

    fake.buy = _buy
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "processing"
    (tx,) = _txs(db_session)
    assert tx.status is TransactionStatus.processing
    assert db_session.query(Transaction).filter_by(type=TransactionType.refund).count() == 0
    assert _balance(db_session) == Decimal("100000.00") - tx.amount
    # The key was stored before the call, so reconcile can find it.
    assert tx.meta["sogo_idempotency_key"] == sogo_idempotency_key(tx.reference)
    assert "sogo_reference" not in tx.meta


@pytest.mark.asyncio
async def test_purchase_replay_same_key_returns_cached(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    key = str(uuid4())
    r1 = await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    r2 = await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["data"] == r2.json()["data"]
    assert len(_txs(db_session)) == 1
    assert len(get_fake_sogo().buy_calls) == 1
    assert _balance(db_session) == Decimal("100000.00") - Decimal("40850.00")


@pytest.mark.asyncio
async def test_purchase_in_flight_409(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = get_fake_sogo()
    real_buy = fake.buy

    async def _boom(**kw):
        await real_buy(**kw)
        raise RuntimeError("crash after the call")

    fake.buy = _boom
    key = str(uuid4())
    with pytest.raises(RuntimeError):
        await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    r2 = await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "TX_IN_FLIGHT"
    assert len(fake.buy_calls) == 1
    assert len(_txs(db_session)) == 1


@pytest.mark.asyncio
async def test_purchase_flag_off_503(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "BILL_GIFT_CARDS_ENABLED", False)
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert _txs(db_session) == []


@pytest.mark.asyncio
async def test_purchase_limit_422_with_reason(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "GIFT_CARD_MAX_PER_TX_NGN", Decimal("1000"))
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "GIFT_CARD_LIMIT"
    assert err["details"]["reason"] == "per_tx"
    assert _txs(db_session) == []


@pytest.mark.asyncio
async def test_purchase_invalid_amount_and_unknown_product(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    r = await client.post(URL, json=_body(amount="30"), headers=_hdrs(headers, pin))
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "INVALID_GIFT_CARD_AMOUNT"
    r = await client.post(URL, json=_body(product_id=99999), headers=_hdrs(headers, pin))
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "UNKNOWN_GIFT_CARD_PRODUCT"


@pytest.mark.asyncio
async def test_purchase_sogo_down_before_tx_503(client, db_session, monkeypatch):
    from app.integrations.sogo.errors import SogoTemporaryError

    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)

    async def _boom(**kw):
        raise SogoTemporaryError("boom", 503)

    monkeypatch.setattr(get_fake_sogo(), "calculate", _boom)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "GIFT_CARD_PROVIDER_UNAVAILABLE"
    assert _txs(db_session) == []


@pytest.mark.asyncio
async def test_purchase_sogo_temporary_error_holds(client, db_session):
    from app.integrations.sogo.errors import SogoTemporaryError

    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)

    async def _buy(**kw):
        raise SogoTemporaryError("busy", 503)

    get_fake_sogo().buy = _buy
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "processing"
    (tx,) = _txs(db_session)
    assert tx.status is TransactionStatus.processing
    assert db_session.query(Transaction).filter_by(type=TransactionType.refund).count() == 0


@pytest.mark.asyncio
async def test_replay_after_failed_purchase_returns_cached_failure(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session, amount=Decimal("50000.00"))
    pin = await _pin_token(client, headers)
    fake = get_fake_sogo()
    real_buy = fake.buy

    async def _buy(**kw):
        fake.will_fail_buy(kw["idempotency_key"], "insufficient_funds")
        return await real_buy(**kw)

    fake.buy = _buy
    key = str(uuid4())
    r1 = await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    r2 = await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    assert r1.json()["data"]["status"] == r2.json()["data"]["status"] == "failed"
    assert r1.json()["data"] == r2.json()["data"]
    assert len(_txs(db_session)) == 1
    assert len(fake.buy_calls) == 1
    assert _balance(db_session) == Decimal("50000.00")


def _lock_key(db) -> str:
    user = db.query(User).filter(User.email == "e@e.co").one()
    return f"gift_card:purchase_lock:{user.id}"


@pytest.mark.asyncio
async def test_concurrent_purchase_lock_held_409(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    await client.fake_redis.set(_lock_key(db_session), "someone-else", ex=120)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "GIFT_CARD_PURCHASE_IN_PROGRESS"
    assert err["message"] == "Another gift card purchase is in progress. Try again in a moment."
    assert _txs(db_session) == []
    assert get_fake_sogo().buy_calls == []
    # Another holder's lock is never deleted by us.
    assert await client.fake_redis.get(_lock_key(db_session)) == "someone-else"


@pytest.mark.asyncio
async def test_lock_released_after_purchase(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session, amount=Decimal("90000.00"))
    pin = await _pin_token(client, headers)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200
    assert await client.fake_redis.get(_lock_key(db_session)) is None
    # Also after a permanent failure.
    fake = get_fake_sogo()
    real_buy = fake.buy

    async def _buy(**kw):
        fake.will_fail_buy(kw["idempotency_key"], "insufficient_funds")
        return await real_buy(**kw)

    fake.buy = _buy
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.json()["data"]["status"] == "failed"
    assert await client.fake_redis.get(_lock_key(db_session)) is None


@pytest.mark.asyncio
async def test_redis_down_fails_closed(client, db_session, monkeypatch):
    from redis.exceptions import ConnectionError as RedisConnectionError

    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    real_set = client.fake_redis.set

    async def _set(name, value, *a, **kw):
        if str(name).startswith("gift_card:purchase_lock:"):
            raise RedisConnectionError("down")
        return await real_set(name, value, *a, **kw)

    monkeypatch.setattr(client.fake_redis, "set", _set)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "GIFT_CARD_PROVIDER_UNAVAILABLE"
    assert _txs(db_session) == []
    assert get_fake_sogo().buy_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "status", "code"),
    [("over_cap", 423, "WALLET_SPEND_LOCKED"), ("migrating", 409, "BALANCE_MOVING")],
)
async def test_purchase_spend_locked_maps_by_reason(client, db_session, reason, status, code):
    from app.db.models._enums import SpendLockReason

    _, headers = await _seed_logged_in_user(client)
    user = _fund(db_session)
    w = db_session.query(Wallet).filter(Wallet.user_id == user.id).one()
    w.spend_locked = True
    w.spend_locked_reason = SpendLockReason(reason)
    db_session.commit()
    pin = await _pin_token(client, headers)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == status, r.text
    assert r.json()["error"]["code"] == code
    assert get_fake_sogo().buy_calls == []
    assert _balance(db_session) == Decimal("100000.00")


@pytest.mark.asyncio
async def test_restricted_user_cannot_buy_gift_card(client, db_session):
    """AML Task 5a: 423 ACCOUNT_RESTRICTED, no Sogo call, nothing debited."""
    from app.db.models._enums import UserAccessState

    _, headers = await _seed_logged_in_user(client)
    user = _fund(db_session)
    pin = await _pin_token(client, headers)
    user.access_state = UserAccessState.restricted
    db_session.commit()
    calls_before = len(get_fake_sogo().buy_calls)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 423, r.text
    assert r.json()["error"]["code"] == "ACCOUNT_RESTRICTED"
    assert len(get_fake_sogo().buy_calls) == calls_before
    assert _balance(db_session) == Decimal("100000.00")
