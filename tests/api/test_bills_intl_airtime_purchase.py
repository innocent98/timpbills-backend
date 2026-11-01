"""API tests for the international airtime purchase. The fake echoes the
foreign amount as the delivered amount, as the real sandbox does
(docs/captures/vtpass-intl-airtime)."""

import json
from decimal import Decimal
from pathlib import Path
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
from app.integrations.vtpass import factory as _vtpass_factory
from app.integrations.vtpass.base import ProviderTemporaryFailure
from app.integrations.vtpass.client import translate_response
from app.main import app
from app.services.bill_service import BillService
from app.services.token_store import RedisTokenStore
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService

import tests.e2e.test_auth_full_flows as _e2e_mod
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

_test_email_client = FakeEmailClient()
URL = "/api/v1/bills/airtime/international"
VARIATIONS = "/api/v1/bills/airtime/international/variations"
CAPTURES = Path(__file__).parents[2] / "docs" / "captures" / "vtpass-intl-airtime"
# 5 GHS at the fake rate of 132.23.
CHARGE = Decimal("661.15")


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
        c.fake_redis = fake_redis
        yield c
    limiter.enabled = True
    _e2e_mod._e2e_email_client = _orig
    await fake_redis.aclose()
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _intl_on(monkeypatch):
    monkeypatch.setattr(settings, "BILL_INTL_AIRTIME_ENABLED", True)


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
    user = db.query(User).filter(User.email == "e@e.co").one()
    db.expire_all()
    return db.query(Wallet).filter(Wallet.user_id == user.id).one().balance


def _body(**over) -> dict:
    return {
        "country_code": "GH",
        "operator_id": "5",
        "variation_code": "5",
        "phone": "+233241234567",
        "amount": "5",
        "expected_amount": str(CHARGE),
        **over,
    }


def _hdrs(headers, pin, key=None) -> dict:
    return {**headers, "X-Pin-Token": pin, "Idempotency-Key": key or str(uuid4())}


async def _ready(client, db):
    _, headers = await _seed_logged_in_user(client)
    _fund(db)
    return headers, await _pin_token(client, headers)


def _txs(db):
    return db.query(Transaction).filter_by(type=TransactionType.international_airtime).all()


def _svc(client, db) -> BillService:
    return BillService(
        db=db,
        tx_svc=TransactionService(db=db),
        wallet_svc=WalletService(db=db),
        provider=_vtpass_factory.get_fake_singleton(),
        redis=client.fake_redis,
    )


@pytest.mark.asyncio
async def test_variations_lists_flexible_and_fixed(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(VARIATIONS, params={"operator_id": "5"}, headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["operator_id"] == "5"
    assert data["currency"] == "GHS"
    flexible, fixed = data["variations"]
    assert flexible == {
        "variation_code": "5",
        "name": "Enter flexible amount",
        "fixed_price": False,
        "foreign_amount": None,
        "min_amount": "1.00",
        "max_amount": "500.00",
        "rate": "132.23",
        "charged_amount": None,
    }
    assert fixed["fixed_price"] is True
    assert fixed["charged_amount"] == "330.56"


@pytest.mark.asyncio
async def test_variations_empty_is_200_and_not_cached(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(VARIATIONS, params={"operator_id": "278"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["variations"] == []
    assert await client.fake_redis.get("vtpass:intl:variations:278") is None


@pytest.mark.asyncio
async def test_variations_provider_failure_is_503(client):
    _, headers = await _seed_logged_in_user(client)
    fake = _vtpass_factory.get_fake_singleton()

    async def _boom(**kw):
        raise ProviderTemporaryFailure("down")

    fake.list_intl_variations = _boom
    r = await client.get(VARIATIONS, params={"operator_id": "5"}, headers=headers)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "VTPASS_UNAVAILABLE"


@pytest.mark.asyncio
async def test_flexible_purchase_debits_charge_with_no_false_refund(client, db_session):
    """The trap: VTPass echoes 5 as the amount. It must not read as N5
    delivered of N661.15, or the partial path refunds the user."""
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "success"
    assert data["amount"] == "661.15"
    assert data["foreign_amount"] == "5.00"
    assert data["currency"] == "GHS"

    tx = _txs(db_session)[0]
    assert tx.amount == CHARGE
    assert tx.status == TransactionStatus.success
    assert tx.meta["service_id"] == "foreign-airtime"
    assert tx.meta["phone"] == "233241234567"
    assert tx.meta["foreign_amount"] == "5.00"
    assert tx.meta["foreign_currency"] == "GHS"
    assert tx.meta["rate"] == "132.23"
    assert tx.meta["provider_reported_amount"] == "5.00"
    assert "partial_delivery" not in tx.meta
    assert db_session.query(Transaction).filter_by(type=TransactionType.refund).count() == 0
    assert _balance(db_session) == Decimal("20000.00") - CHARGE


@pytest.mark.asyncio
async def test_fixed_purchase_charges_charged_amount_and_ignores_client_amount(
    client,
    db_session,
):
    headers, pin = await _ready(client, db_session)
    fake = _vtpass_factory.get_fake_singleton()
    r = await client.post(
        URL,
        json=_body(variation_code="18263", amount="400", expected_amount="330.56"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 200, r.text
    assert _balance(db_session) == Decimal("19669.44")
    # VTPass got the variation's own foreign amount, not the client's.
    assert fake.last_intl_purchase["foreign_amount"] == Decimal("2.50")


@pytest.mark.asyncio
async def test_kobo_rounding_half_up(client, db_session):
    headers, pin = await _ready(client, db_session)
    r = await client.post(
        URL,
        json=_body(amount="1.25", expected_amount="165.29"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 200, r.text  # 132.23 x 1.25 = 165.2875


@pytest.mark.asyncio
async def test_rate_moved_is_409_price_changed_no_tx_no_debit(client, db_session):
    headers, pin = await _ready(client, db_session)
    r = await client.post(
        URL,
        json=_body(expected_amount="600.00"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "PRICE_CHANGED"
    assert err["details"]["current_amount"] == "661.15"
    assert _txs(db_session) == []
    assert _balance(db_session) == Decimal("20000.00")


@pytest.mark.asyncio
async def test_price_comes_from_a_live_fetch_not_the_browse_cache(client, db_session):
    headers, pin = await _ready(client, db_session)
    await client.get(VARIATIONS, params={"operator_id": "5"}, headers=headers)
    fake = _vtpass_factory.get_fake_singleton()
    orig = fake.list_intl_variations

    async def _moved(**kw):
        out = await orig(**kw)
        rows = [
            v.model_copy(update={"rate": Decimal("140.00")}) if not v.fixed else v
            for v in out.variations
        ]
        return out.model_copy(update={"variations": rows})

    fake.list_intl_variations = _moved
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 409
    assert r.json()["error"]["details"]["current_amount"] == "700.00"


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", ["0.50", "500.01"])
async def test_flexible_amount_outside_range_is_400(client, db_session, amount):
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(amount=amount), headers=_hdrs(headers, pin))
    assert r.status_code == 400
    err = r.json()["error"]
    assert err["code"] == "INVALID_AMOUNT"
    assert err["details"] == {"min_amount": "1.00", "max_amount": "500.00"}
    assert _txs(db_session) == []


@pytest.mark.asyncio
async def test_flexible_without_amount_is_400(client, db_session):
    headers, pin = await _ready(client, db_session)
    body = _body()
    body.pop("amount")
    r = await client.post(URL, json=body, headers=_hdrs(headers, pin))
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID_AMOUNT"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "over",
    [
        {"amount": "1.234"},
        {"phone": "12"},
        {"country_code": "ghana"},
        {"operator_id": "abc"},
        {"expected_amount": "0"},
    ],
)
async def test_bad_shapes_are_422(client, db_session, over):
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(**over), headers=_hdrs(headers, pin))
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_operator_from_another_country_is_400(client, db_session):
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(country_code="GB"), headers=_hdrs(headers, pin))
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "UNKNOWN_INTL_OPERATOR"
    assert _txs(db_session) == []


@pytest.mark.asyncio
async def test_unknown_variation_is_400(client, db_session):
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(variation_code="nope"), headers=_hdrs(headers, pin))
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "UNKNOWN_INTL_VARIATION"


@pytest.mark.asyncio
async def test_empty_live_catalog_is_503_with_no_debit_and_key_released(client, db_session):
    """Operators can return no variations on a repeat call: that is an
    outage, and the same key must be reusable."""
    headers, pin = await _ready(client, db_session)
    fake = _vtpass_factory.get_fake_singleton()
    orig = fake.list_intl_variations

    async def _empty(**kw):
        out = await orig(**kw)
        return out.model_copy(update={"variations": []})

    fake.list_intl_variations = _empty
    key = str(uuid4())
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "VTPASS_UNAVAILABLE"
    assert _txs(db_session) == []
    fake.list_intl_variations = orig
    r2 = await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    assert r2.status_code == 200, r2.text


@pytest.mark.asyncio
async def test_same_key_replays_with_one_debit(client, db_session):
    headers, pin = await _ready(client, db_session)
    key = str(uuid4())
    r1 = await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    r2 = await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    assert r1.json()["data"]["reference"] == r2.json()["data"]["reference"]
    assert len(_txs(db_session)) == 1
    assert _balance(db_session) == Decimal("20000.00") - CHARGE


@pytest.mark.asyncio
async def test_same_key_different_body_is_409_conflict(client, db_session):
    headers, pin = await _ready(client, db_session)
    key = str(uuid4())
    await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    r = await client.post(
        URL,
        json=_body(amount="6", expected_amount="793.38"),
        headers=_hdrs(headers, pin, key),
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"


@pytest.mark.asyncio
async def test_transport_failure_stays_processing_then_requery_settles_without_refund(
    client,
    db_session,
):
    headers, pin = await _ready(client, db_session)
    fake = _vtpass_factory.get_fake_singleton()

    async def _timeout(**kw):
        raise ProviderTemporaryFailure("vtpass network error: ReadTimeout")

    fake.purchase_intl_airtime = _timeout
    key = str(uuid4())
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    assert r.json()["data"]["status"] == "processing"
    assert _balance(db_session) == Decimal("20000.00") - CHARGE
    r2 = await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    assert r2.json()["data"]["reference"] == r.json()["data"]["reference"]

    tx = _txs(db_session)[0]
    cap = json.loads((CAPTURES / "pay-ranged-5-requery.json").read_text())["response"]
    result = translate_response(cap, request_id=tx.reference, requested=tx.amount)
    _svc(client, db_session).apply_provider_result(tx=tx, amount=tx.amount, result=result)
    assert tx.status == TransactionStatus.success
    assert db_session.query(Transaction).filter_by(type=TransactionType.refund).count() == 0
    assert _balance(db_session) == Decimal("20000.00") - CHARGE


@pytest.mark.asyncio
async def test_captured_pending_stays_processing_with_debit_held(client, db_session):
    headers, pin = await _ready(client, db_session)
    fake = _vtpass_factory.get_fake_singleton()
    cap = json.loads((CAPTURES / "pay-pending-number.json").read_text())["response"]

    async def _pending(*, request_id, amount_ngn, **kw):
        return translate_response(cap, request_id=request_id, requested=amount_ngn)

    fake.purchase_intl_airtime = _pending
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.json()["data"]["status"] == "processing"
    assert _balance(db_session) == Decimal("20000.00") - CHARGE


@pytest.mark.asyncio
async def test_failed_purchase_refunds_in_full(client, db_session):
    headers, pin = await _ready(client, db_session)
    fake = _vtpass_factory.get_fake_singleton()
    orig = fake.purchase_intl_airtime

    async def _fail(*, request_id, **kw):
        fake.will_fail(request_id)
        return await orig(request_id=request_id, **kw)

    fake.purchase_intl_airtime = _fail
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.json()["data"]["status"] == "failed"
    assert _balance(db_session) == Decimal("20000.00")


@pytest.mark.asyncio
async def test_flag_off_is_503_before_any_debit(client, db_session, monkeypatch):
    headers, pin = await _ready(client, db_session)
    monkeypatch.setattr(settings, "BILL_INTL_AIRTIME_ENABLED", False)
    r1 = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    r2 = await client.get(VARIATIONS, params={"operator_id": "5"}, headers=headers)
    for r in (r1, r2):
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert _balance(db_session) == Decimal("20000.00")


@pytest.mark.asyncio
async def test_missing_pin_token_and_idempotency_key_rejected(client, db_session):
    headers, pin = await _ready(client, db_session)
    r1 = await client.post(URL, json=_body(), headers={**headers, "Idempotency-Key": "k"})
    r2 = await client.post(URL, json=_body(), headers={**headers, "X-Pin-Token": pin})
    assert r1.status_code in (400, 401, 403)
    assert r2.status_code in (400, 422)
    assert _txs(db_session) == []


def _delivered(tx, *, unit_price="5", total=635.0):
    cap = json.loads((CAPTURES / "pay-ranged-5.json").read_text())["response"]
    cap["content"]["transactions"].update(unit_price=unit_price, total_amount=total)
    return translate_response(cap, request_id=tx.reference, requested=tx.amount)


async def _processing_tx(client, db_session):
    headers, pin = await _ready(client, db_session)
    fake = _vtpass_factory.get_fake_singleton()

    async def _timeout(**kw):
        raise ProviderTemporaryFailure("vtpass network error: ReadTimeout")

    fake.purchase_intl_airtime = _timeout
    await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    return _txs(db_session)[0]


@pytest.mark.asyncio
async def test_figures_that_fit_are_not_flagged(client, db_session):
    tx = await _processing_tx(client, db_session)
    _svc(client, db_session).apply_provider_result(
        tx=tx,
        amount=tx.amount,
        result=_delivered(tx),
    )
    assert "delivery_amount_mismatch" not in tx.meta
    assert tx.meta["provider_total_amount"] == "635.0"
    assert tx.meta["provider_amount_label"] == "NGN5"


@pytest.mark.asyncio
async def test_requery_rounding_of_amount_is_not_a_mismatch(client, db_session):
    tx = await _processing_tx(client, db_session)
    result = _delivered(tx).model_copy(update={"delivered_amount_ngn": Decimal("6.00")})
    _svc(client, db_session).apply_provider_result(tx=tx, amount=tx.amount, result=result)
    assert "delivery_amount_mismatch" not in tx.meta


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "over",
    [{"unit_price": "7"}, {"total": 4.8}],
    ids=["unknown-figure", "vtpass-debited-far-less-than-the-charge"],
)
async def test_mismatch_flags_and_alerts_but_never_refunds(client, db_session, over):
    """If live reads `amount` as naira, VTPass debits about N5 on a N661.15
    charge. Ops must hear of it, and the user keeps the success state."""
    tx = await _processing_tx(client, db_session)
    _svc(client, db_session).apply_provider_result(
        tx=tx,
        amount=tx.amount,
        result=_delivered(tx, **over),
    )
    assert tx.meta["delivery_amount_mismatch"] is True
    assert tx.status == TransactionStatus.success
    assert db_session.query(Transaction).filter_by(type=TransactionType.refund).count() == 0
    assert _balance(db_session) == Decimal("20000.00") - CHARGE


@pytest.mark.asyncio
async def test_empty_operator_list_is_not_cached(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    await client.get(
        "/api/v1/bills/airtime/international/operators",
        params={"code": "GB"},
        headers=headers,
    )
    assert await client.fake_redis.get("vtpass:intl:operators:GB") is None
