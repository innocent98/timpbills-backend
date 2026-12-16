"""API tests for /bills/showmax: plans, purchase, price check, gating,
and the voucher email. Money path."""

import json
from pathlib import Path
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
from app.integrations.vtpass.base import ProviderPermanentFailure, ProviderTemporaryFailure
from app.main import app
from app.services.bill_service import BillService
from app.integrations.vtpass.client import translate_response
from app.services.notification_service import (
    NotificationEvent,
    NotificationService,
    build_showmax_voucher_context,
)
from app.services.token_store import RedisTokenStore
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService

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
        "expected_amount": "8500.00",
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
    full = data["plans"][0]
    assert Decimal(full["price"]) == Decimal("8400.00")
    assert Decimal(full["service_fee"]) == Decimal("100.00")
    assert Decimal(full["total_amount"]) == Decimal("8500.00")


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
    assert set(data) == {"reference", "status", "plan_name", "amount", "fee"}
    assert data["status"] == "success"
    assert data["plan_name"] == "Full 3 Months"
    assert Decimal(data["amount"]) == Decimal("8500.00")
    assert Decimal(data["fee"]) == Decimal("100.00")
    assert _balance(db_session) == Decimal("11500.00")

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
    assert _balance(db_session) == Decimal("11500.00")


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
    assert err["details"] == {"current_amount": "8500.00"}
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
    assert r.status_code == 200, r.text
    assert r.json()["data"]["providers"]
    assert "showmax" not in [p["id"] for p in r.json()["data"]["providers"]]


@pytest.mark.asyncio
async def test_cable_providers_send_the_showmax_logo_apart(client):
    """ShowMax stays out of `providers` (installed apps treat every entry
    there as a smartcard provider), but the app needs its logo."""
    _, headers = await _seed_logged_in_user(client)
    r = await client.get("/api/v1/bills/cable/providers", headers=headers)
    assert r.status_code == 200, r.text
    streaming = r.json()["data"]["streaming"]
    assert [p["id"] for p in streaming] == ["showmax"]
    assert streaming[0]["image"].startswith("https://")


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
async def test_unverified_email_gets_push_but_no_voucher_email(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    user = _fund(db_session)
    pin = await _pin_token(client, headers)
    user.email_verified = False
    db_session.commit()
    emails_before = len(_fake_email_singleton.sent)
    pushes_before = len(_fake_push_singleton.sent)

    r = await client.post("/api/v1/bills/showmax", json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    tx = db_session.query(Transaction).filter_by(reference=r.json()["data"]["reference"]).one()
    voucher = tx.meta["delivered_items"][0]["value"]  # stays on the tx
    assert len(_fake_email_singleton.sent) == emails_before
    pushes = _fake_push_singleton.sent[pushes_before:]
    assert [p.data.get("event") for p in pushes] == ["showmax_voucher_delivered"]
    assert all(voucher not in p.body for p in pushes)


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


# ── Retry safety (no double debit) ──────────────────────────────────────


@pytest.mark.asyncio
async def test_transport_failure_same_key_retry_is_one_debit(client, db_session):
    """ConnectTimeout-style failures surface as ProviderTemporaryFailure:
    the tx stays processing with the debit held, and a same-key retry
    replays the cached response instead of debiting again."""
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()

    async def _timeout(**kw):
        raise ProviderTemporaryFailure("vtpass network error: ConnectTimeout")

    fake.purchase_showmax = _timeout
    key = str(uuid4())
    r1 = await client.post("/api/v1/bills/showmax", json=_body(), headers=_hdrs(headers, pin, key))
    r2 = await client.post("/api/v1/bills/showmax", json=_body(), headers=_hdrs(headers, pin, key))
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["data"]["status"] == "processing"
    assert r2.json()["data"]["reference"] == r1.json()["data"]["reference"]
    assert db_session.query(Transaction).filter_by(type=TransactionType.cable).count() == 1
    assert _balance(db_session) == Decimal("11500.00")


@pytest.mark.asyncio
async def test_unexpected_error_keeps_key_held_so_retry_is_409_in_flight(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()

    async def _boom(**kw):
        raise RuntimeError("unexpected")

    fake.purchase_showmax = _boom
    key = str(uuid4())
    with pytest.raises(RuntimeError):
        await client.post("/api/v1/bills/showmax", json=_body(), headers=_hdrs(headers, pin, key))
    # The sentinel outlives the old 60s window: inspect the real TTL.
    user = db_session.query(User).filter(User.email == "e@e.co").one()
    ttl = await client.fake_redis.ttl(f"idempotency:{user.id}:{key}")
    assert ttl > 23 * 60 * 60
    r2 = await client.post("/api/v1/bills/showmax", json=_body(), headers=_hdrs(headers, pin, key))
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "TX_IN_FLIGHT"
    assert db_session.query(Transaction).filter_by(type=TransactionType.cable).count() == 1
    assert _balance(db_session) == Decimal("11500.00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,method,body",
    [
        (
            "/api/v1/bills/airtime",
            "purchase_airtime",
            {"network": "MTN", "phone": "08011111111", "amount": "500.00"},
        ),
        (
            "/api/v1/bills/data",
            "purchase_data",
            {"network": "MTN", "phone": "08011111111", "variation_code": "mtn-1gb-monthly"},
        ),
        (
            "/api/v1/bills/cable",
            "purchase_cable",
            {
                "service_id": "dstv",
                "smartcard_number": "1234567890",
                "mode": "change",
                "variation_code": "dstv-premium",
            },
        ),
        (
            "/api/v1/bills/electricity",
            "purchase_electricity",
            {
                "service_id": "ikeja-electric",
                "meter_number": "1234567890123",
                "meter_type": "prepaid",
                "amount": "2000.00",
            },
        ),
    ],
)
async def test_every_purchase_endpoint_keeps_key_on_unexpected_error(
    client,
    db_session,
    path,
    method,
    body,
):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session, amount=Decimal("150000.00"))
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()

    async def _boom(**kw):
        raise RuntimeError("unexpected")

    setattr(fake, method, _boom)
    key = str(uuid4())
    try:
        r1 = await client.post(path, json=body, headers=_hdrs(headers, pin, key))
    except RuntimeError:
        pass
    else:
        raise AssertionError(r1.text)
    debited = _balance(db_session)
    assert debited < Decimal("150000.00")
    r2 = await client.post(path, json=body, headers=_hdrs(headers, pin, key))
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "TX_IN_FLIGHT"
    assert _balance(db_session) == debited


@pytest.mark.asyncio
async def test_raising_dispatch_still_returns_200_for_delivered_purchase(
    client,
    db_session,
    monkeypatch,
):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)

    def _boom(**kw):
        raise RuntimeError("broker down")

    monkeypatch.setattr("app.workers.tasks.notification_tasks.dispatch_delay", _boom)
    key = str(uuid4())
    r = await client.post("/api/v1/bills/showmax", json=_body(), headers=_hdrs(headers, pin, key))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "success"
    r2 = await client.post("/api/v1/bills/showmax", json=_body(), headers=_hdrs(headers, pin, key))
    assert r2.json()["data"]["reference"] == r.json()["data"]["reference"]
    assert _balance(db_session) == Decimal("11500.00")


@pytest.mark.asyncio
async def test_plan_lookup_failure_is_503_no_tx_and_key_released(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()
    real = fake.list_service_plans

    async def _down(**kw):
        raise ProviderTemporaryFailure("vtpass network error: ConnectTimeout")

    fake.list_service_plans = _down
    key = str(uuid4())
    before = db_session.query(Transaction).count()
    r = await client.post("/api/v1/bills/showmax", json=_body(), headers=_hdrs(headers, pin, key))
    assert r.status_code == 503, r.text
    assert r.json()["error"]["code"] == "VTPASS_UNAVAILABLE"
    assert db_session.query(Transaction).count() == before
    assert _balance(db_session) == Decimal("20000.00")

    fake.list_service_plans = real  # key was released: same-key retry works
    r2 = await client.post("/api/v1/bills/showmax", json=_body(), headers=_hdrs(headers, pin, key))
    assert r2.status_code == 200, r2.text
    assert _balance(db_session) == Decimal("11500.00")


@pytest.mark.asyncio
async def test_reconcile_delivered_showmax_sends_voucher_email(client, db_session):
    """Purchase times out (tx processing); the later requery result goes
    through apply_provider_result and the voucher email still goes out."""
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()

    async def _timeout(**kw):
        raise ProviderTemporaryFailure("vtpass network error: ReadTimeout")

    fake.purchase_showmax = _timeout
    r = await client.post("/api/v1/bills/showmax", json=_body(), headers=_hdrs(headers, pin))
    assert r.json()["data"]["status"] == "processing"
    tx = db_session.query(Transaction).filter_by(reference=r.json()["data"]["reference"]).one()

    cap = json.loads(
        (
            Path(__file__).parents[2]
            / "docs"
            / "captures"
            / "vtpass-education"
            / "showmax_requery.json"
        ).read_text()
    )
    result = translate_response(cap, request_id=tx.reference, requested=tx.amount)
    emails_before = len(_fake_email_singleton.sent)
    pushes_before = len(_fake_push_singleton.sent)
    svc = BillService(
        db=db_session,
        tx_svc=TransactionService(db=db_session),
        wallet_svc=WalletService(db=db_session),
        provider=fake,
        redis=client.fake_redis,
    )
    svc.apply_provider_result(tx=tx, amount=tx.amount, result=result)

    new = _fake_email_singleton.sent[emails_before:]
    assert any("PLACEHOLDER-VOUCHER" in e.code_or_body for e in new)
    assert [p.data.get("event") for p in _fake_push_singleton.sent[pushes_before:]] == [
        "showmax_voucher_delivered"
    ]


@pytest.mark.asyncio
async def test_data_plan_lookup_failure_is_503_and_key_released(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()
    real = fake.list_data_plans

    async def _down(**kw):
        raise ProviderTemporaryFailure("vtpass network error: ConnectTimeout")

    fake.list_data_plans = _down
    body = {"network": "MTN", "phone": "08011111111", "variation_code": "mtn-1gb-monthly"}
    key = str(uuid4())
    before = db_session.query(Transaction).count()
    r = await client.post("/api/v1/bills/data", json=body, headers=_hdrs(headers, pin, key))
    assert r.status_code == 503, r.text
    assert r.json()["error"]["code"] == "VTPASS_UNAVAILABLE"
    assert db_session.query(Transaction).count() == before
    assert _balance(db_session) == Decimal("20000.00")
    fake.list_data_plans = real
    r2 = await client.post("/api/v1/bills/data", json=body, headers=_hdrs(headers, pin, key))
    assert r2.status_code == 200, r2.text


@pytest.mark.asyncio
async def test_cable_change_plan_lookup_failure_is_503_and_key_released(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session, amount=Decimal("150000.00"))
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()
    real = fake.list_cable_plans

    async def _down(**kw):
        raise ProviderTemporaryFailure("vtpass network error: ConnectTimeout")

    fake.list_cable_plans = _down
    body = {
        "service_id": "dstv",
        "smartcard_number": "1234567890",
        "mode": "change",
        "variation_code": "dstv-premium",
    }
    key = str(uuid4())
    before = db_session.query(Transaction).count()
    r = await client.post("/api/v1/bills/cable", json=body, headers=_hdrs(headers, pin, key))
    assert r.status_code == 503, r.text
    assert r.json()["error"]["code"] == "VTPASS_UNAVAILABLE"
    assert db_session.query(Transaction).count() == before
    assert _balance(db_session) == Decimal("150000.00")
    fake.list_cable_plans = real
    r2 = await client.post("/api/v1/bills/cable", json=body, headers=_hdrs(headers, pin, key))
    assert r2.status_code == 200, r2.text


@pytest.mark.asyncio
async def test_raising_failure_notification_does_not_escape_after_refund(
    client,
    db_session,
    monkeypatch,
):
    from app.integrations.vtpass.base import ProviderPermanentFailure

    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()

    async def _reject(**kw):
        raise ProviderPermanentFailure("rejected")

    def _boom(**kw):
        raise RuntimeError("template fault")

    fake.purchase_showmax = _reject
    monkeypatch.setattr("app.services.bill_service._notify_bill_failure_refund", _boom)
    r = await client.post("/api/v1/bills/showmax", json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "failed"
    assert _balance(db_session) == Decimal("20000.00")  # refunded
    refunds = db_session.query(Transaction).filter_by(type=TransactionType.refund).count()
    assert refunds == 1


@pytest.mark.asyncio
async def test_cable_change_permanent_plan_lookup_failure_is_503_and_key_released(
    client, db_session,
):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session, amount=Decimal("150000.00"))
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()
    real = fake.list_cable_plans

    async def _bad(**kw):
        raise ProviderPermanentFailure("vtpass service-variations: code=012 no product")

    fake.list_cable_plans = _bad
    body = {
        "service_id": "dstv",
        "smartcard_number": "1234567890",
        "mode": "change",
        "variation_code": "dstv-premium",
    }
    key = str(uuid4())
    before = db_session.query(Transaction).count()
    r = await client.post("/api/v1/bills/cable", json=body, headers=_hdrs(headers, pin, key))
    assert r.status_code == 503, r.text
    assert r.json()["error"]["code"] == "VTPASS_UNAVAILABLE"
    assert db_session.query(Transaction).count() == before
    fake.list_cable_plans = real
    r2 = await client.post("/api/v1/bills/cable", json=body, headers=_hdrs(headers, pin, key))
    assert r2.status_code == 200, r2.text


@pytest.mark.asyncio
async def test_data_permanent_plan_lookup_failure_is_503_and_key_released(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()
    real = fake.list_data_plans

    async def _bad(**kw):
        raise ProviderPermanentFailure("vtpass service-variations: code=012 no product")

    fake.list_data_plans = _bad
    body = {"network": "MTN", "phone": "08011111111", "variation_code": "mtn-1gb-monthly"}
    key = str(uuid4())
    r = await client.post("/api/v1/bills/data", json=body, headers=_hdrs(headers, pin, key))
    assert r.status_code == 503, r.text
    assert r.json()["error"]["code"] == "VTPASS_UNAVAILABLE"
    fake.list_data_plans = real
    r2 = await client.post("/api/v1/bills/data", json=body, headers=_hdrs(headers, pin, key))
    assert r2.status_code == 200, r2.text


@pytest.mark.asyncio
async def test_in_flight_409_carries_the_transaction_reference(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()

    async def _boom(**kw):
        raise RuntimeError("unexpected")

    fake.purchase_showmax = _boom
    key = str(uuid4())
    with pytest.raises(RuntimeError):
        await client.post("/api/v1/bills/showmax", json=_body(), headers=_hdrs(headers, pin, key))
    tx = db_session.query(Transaction).one()
    r2 = await client.post("/api/v1/bills/showmax", json=_body(), headers=_hdrs(headers, pin, key))
    assert r2.status_code == 409
    err = r2.json()["error"]
    assert err["code"] == "TX_IN_FLIGHT"
    assert err["details"] == {"reference": tx.reference}
    # TTL untouched by the reference write.
    user = db_session.query(User).filter(User.email == "e@e.co").one()
    assert await client.fake_redis.ttl(f"idempotency:{user.id}:{key}") > 23 * 60 * 60


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["+2348011111111", "2348011111111", "08011111111"])
async def test_showmax_phone_is_normalised_to_local_form(client, db_session, raw):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()
    seen = {}
    real = fake.purchase_showmax

    async def _spy(**kw):
        seen.update(kw)
        return await real(**kw)

    fake.purchase_showmax = _spy
    r = await client.post(
        "/api/v1/bills/showmax", json=_body(phone=raw), headers=_hdrs(headers, pin, str(uuid4()))
    )
    assert r.status_code == 200, r.text
    assert seen["phone"] == "08011111111"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["0801111111a", "0801111111 1", "12345678901", "+23480111111"])
async def test_showmax_bad_phone_is_422(client, db_session, raw):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    r = await client.post(
        "/api/v1/bills/showmax", json=_body(phone=raw), headers=_hdrs(headers, pin, str(uuid4()))
    )
    assert r.status_code == 422, r.text
