"""API tests for /bills/showmax: plans, purchase, price check, gating,
and the voucher email. Money path."""

import json
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

from app.api.deps import (
    _fake_email_singleton,
    _fake_push_singleton,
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
from app.db.models._enums import TransactionType
from app.db.models.notification_log import NotificationLog
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.email.fake import FakeEmailClient
from app.integrations.vtpass import factory as _vtpass_factory
from app.main import app
from app.services.notification_service import (
    NotificationEvent,
    NotificationService,
    build_showmax_voucher_context,
)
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
    _test_email_client.sent.clear()
    _orig = _e2e_mod._e2e_email_client
    _e2e_mod._e2e_email_client = _test_email_client

    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        c.fake_redis = fake_redis  # for idempotency-cache assertions
        yield c
    limiter.enabled = True
    _e2e_mod._e2e_email_client = _orig
    await fake_redis.aclose()
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _showmax_on(monkeypatch):
    monkeypatch.setattr(settings, "BILL_SHOWMAX_ENABLED", True)


async def _pin_token(client, headers) -> str:
    r = await client.post("/api/v1/auth/pin/verify", json={"pin": "8527"}, headers=headers)
    return r.json()["data"]["pin_token"]


def _fund(db, *, amount=Decimal("20000.00")) -> User:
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
    user = db.query(User).filter(User.email == "e@e.co").one()
    return db.query(Wallet).filter(Wallet.user_id == user.id).one().balance


def _body(**over) -> dict:
    return {
        "phone": "08011111111",
        "variation_code": "full_3",
        "expected_amount": "8400.00",
        **over,
    }


def _hdrs(headers, pin, key=None) -> dict:
    return {**headers, "X-Pin-Token": pin, "Idempotency-Key": key or str(uuid4())}


@pytest.mark.asyncio
async def test_plans_returns_real_variation_codes(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get("/api/v1/bills/showmax/plans", headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["service_id"] == "showmax"
    codes = [p["variation_code"] for p in data["plans"]]
    assert codes == ["full_3", "sports-only-1"]


@pytest.mark.asyncio
async def test_purchase_happy_path_no_voucher_in_response_or_idem_cache(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    user = _fund(db_session)
    pin = await _pin_token(client, headers)
    key = str(uuid4())

    r = await client.post(
        "/api/v1/bills/showmax",
        json=_body(),
        headers=_hdrs(headers, pin, key),
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert set(data) == {"reference", "status", "plan_name", "amount"}
    assert data["status"] == "success"
    assert data["plan_name"] == "Full 3 Months"
    assert Decimal(data["amount"]) == Decimal("8400.00")
    assert _balance(db_session) == Decimal("11600.00")

    tx = db_session.query(Transaction).filter_by(reference=data["reference"]).one()
    assert tx.type is TransactionType.cable
    assert tx.meta["service_id"] == "showmax"
    assert tx.meta["provider"] == "Showmax"
    voucher = tx.meta["delivered_items"][0]["value"]
    assert voucher and tx.user_id == user.id

    # The voucher is in neither the response nor the idempotency cache.
    assert voucher not in r.text
    cached = await client.fake_redis.get(f"idempotency:{user.id}:{key}")
    assert cached is not None and voucher not in cached

    replay = await client.post(
        "/api/v1/bills/showmax",
        json=_body(),
        headers=_hdrs(headers, pin, key),
    )
    assert replay.status_code == 200
    assert replay.json()["data"]["reference"] == data["reference"]
    assert voucher not in replay.text
    assert _balance(db_session) == Decimal("11600.00")


@pytest.mark.asyncio
async def test_stale_expected_amount_is_409_with_no_tx_and_no_debit(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    before = db_session.query(Transaction).count()

    r = await client.post(
        "/api/v1/bills/showmax",
        json=_body(expected_amount="7000.00"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 409, r.text
    err = r.json()["error"]
    assert err["code"] == "PRICE_CHANGED"
    assert err["details"] == {"current_amount": "8400.00"}
    assert db_session.query(Transaction).count() == before
    assert _balance(db_session) == Decimal("20000.00")


@pytest.mark.asyncio
async def test_unknown_plan_is_400(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    r = await client.post(
        "/api/v1/bills/showmax",
        json=_body(variation_code="nope"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "UNKNOWN_CABLE_PLAN"
    assert _balance(db_session) == Decimal("20000.00")


@pytest.mark.asyncio
async def test_flag_off_is_503_on_both_routes_before_any_debit(client, db_session, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    monkeypatch.setattr(settings, "BILL_SHOWMAX_ENABLED", False)

    g = await client.get("/api/v1/bills/showmax/plans", headers=headers)
    p = await client.post("/api/v1/bills/showmax", json=_body(), headers=_hdrs(headers, pin))
    for r in (g, p):
        assert r.status_code == 503, r.text
        assert r.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert _balance(db_session) == Decimal("20000.00")


@pytest.mark.asyncio
async def test_missing_pin_token_rejected(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    r = await client.post(
        "/api/v1/bills/showmax",
        json=_body(),
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 401, r.text
    assert r.json()["error"]["code"] == "PIN_TOKEN_REQUIRED"
    assert _balance(db_session) == Decimal("20000.00")


@pytest.mark.asyncio
async def test_missing_idempotency_key_rejected(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    r = await client.post(
        "/api/v1/bills/showmax",
        json=_body(),
        headers={**headers, "X-Pin-Token": pin},
    )
    assert r.status_code == 400
    assert _balance(db_session) == Decimal("20000.00")


@pytest.mark.asyncio
async def test_cable_providers_still_excludes_showmax(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get("/api/v1/bills/cable/providers", headers=headers)
    assert "showmax" not in [p["id"] for p in r.json()["data"]["providers"]]


# ── Voucher email ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_purchase_sends_voucher_email_and_not_generic_or_cable(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    emails_before = len(_fake_email_singleton.sent)
    pushes_before = len(_fake_push_singleton.sent)

    r = await client.post("/api/v1/bills/showmax", json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    tx = db_session.query(Transaction).filter_by(reference=r.json()["data"]["reference"]).one()
    voucher = tx.meta["delivered_items"][0]["value"]

    pushes = _fake_push_singleton.sent[pushes_before:]
    events = [p.data.get("event") for p in pushes]
    assert events == ["showmax_voucher_delivered"]
    # Push never carries the voucher.
    assert all(voucher not in p.body and voucher not in p.title for p in pushes)

    emails = _fake_email_singleton.sent[emails_before:]
    showmax = [e for e in emails if "Showmax" in e.subject]
    assert len(showmax) == 1
    assert voucher in showmax[0].code_or_body
    assert voucher not in showmax[0].subject
    assert not any("DStv" in e.subject or "on its way" in e.subject for e in emails)


@pytest.mark.asyncio
async def test_no_voucher_falls_back_to_generic_bill_success(client, db_session, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()

    class _Drop(dict):
        def __setitem__(self, k, v):  # fake hands out no voucher
            pass

    monkeypatch.setattr(fake, "_vouchers", _Drop())
    pushes_before = len(_fake_push_singleton.sent)
    r = await client.post("/api/v1/bills/showmax", json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    tx = db_session.query(Transaction).filter_by(reference=r.json()["data"]["reference"]).one()
    assert tx.meta["delivery_issue"] == "items_missing"
    events = [p.data.get("event") for p in _fake_push_singleton.sent[pushes_before:]]
    assert events == ["bill_success"]


@pytest.mark.asyncio
async def test_notification_logs_never_hold_the_voucher(db_session):
    user = User(
        email="smxlog@test.co",
        phone="+2348011119999",
        full_name="Log User",
        password_hash="x",
    )
    db_session.add(user)
    db_session.commit()
    voucher = "SECRET-VOUCHER-XYZ-123"
    svc = NotificationService(
        email_client=_test_email_client,
        push_client=_fake_push_singleton,
        db=db_session,
    )
    ctx = build_showmax_voucher_context(
        voucher=voucher,
        plan_name="Full 3 Months",
        amount=Decimal("8400.00"),
        reference="TMP-SMX-LOG",
        when="now",
    )
    _test_email_client.sent.clear()
    await svc.dispatch(
        user_id=str(user.id),
        user_email=user.email,
        event=NotificationEvent.showmax_voucher_delivered,
        context=ctx,
    )
    assert any(voucher in e.code_or_body for e in _test_email_client.sent)
    rows = db_session.query(NotificationLog).filter_by(user_id=user.id).all()
    assert rows
    for row in rows:
        dumped = json.dumps(
            {c.name: str(getattr(row, c.name)) for c in NotificationLog.__table__.columns}
        )
        assert voucher not in dumped
