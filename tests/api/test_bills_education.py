"""API tests for /bills/education: products, JAMB validation, purchase,
gating, idempotency and the PIN email. Money path."""

import json
from decimal import Decimal
from pathlib import Path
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
from app.integrations.vtpass.base import (
    ProviderPermanentFailure,
    ProviderTemporaryFailure,
)
from app.integrations.vtpass.client import translate_response
from app.main import app
from app.services.bill_service import BillService
from app.services.notification_service import (
    NotificationEvent,
    NotificationService,
    build_education_pins_context,
)
from app.services.token_store import RedisTokenStore
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService

import tests.e2e.test_auth_full_flows as _e2e_mod
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

_test_email_client = FakeEmailClient()
CAPTURES = Path(__file__).parents[2] / "docs" / "captures" / "vtpass-education"
PROFILE = "0123456789"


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
def _education_on(monkeypatch):
    monkeypatch.setattr(settings, "BILL_WAEC_ENABLED", True)
    monkeypatch.setattr(settings, "BILL_JAMB_ENABLED", True)


async def _pin_token(client, headers) -> str:
    r = await client.post("/api/v1/auth/pin/verify", json={"pin": "8527"}, headers=headers)
    return r.json()["data"]["pin_token"]


def _fund(db, *, amount=Decimal("50000.00")) -> User:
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


def _waec(**over) -> dict:
    return {
        "service_id": "waec",
        "variation_code": "waecdirect",
        "quantity": 2,
        "expected_amount": "1800.00",
        **over,
    }


def _jamb(**over) -> dict:
    return {
        "service_id": "jamb",
        "variation_code": "utme-mock",
        "quantity": 1,
        "profile_id": PROFILE,
        "expected_amount": "7700.00",
        **over,
    }


def _hdrs(headers, pin, key=None) -> dict:
    return {**headers, "X-Pin-Token": pin, "Idempotency-Key": key or str(uuid4())}


async def _validate_jamb(client, headers, profile=PROFILE, code="utme-mock"):
    return await client.post(
        "/api/v1/bills/education/validate-jamb",
        json={"profile_id": profile, "variation_code": code},
        headers=headers,
    )


# ── Products ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_products_waec_lists_both_services_with_codes_and_prices(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get("/api/v1/bills/education/products?exam=waec", headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["exam"] == "waec"
    by_service = {}
    for p in data["products"]:
        by_service.setdefault(p["service_id"], []).append(p)
    assert set(by_service) == {"waec", "waec-registration"}
    checker = next(p for p in by_service["waec"] if p["variation_code"] == "waecdirect")
    assert checker["price"] == "900.00"
    assert set(checker) == {
        "service_id",
        "variation_code",
        "name",
        "price",
        "validity",
        "max_quantity",
    }
    assert checker["max_quantity"] == 5
    assert all(p["max_quantity"] == 1 for p in by_service["waec-registration"])
    assert data["unavailable_services"] == []


@pytest.mark.asyncio
async def test_products_report_unavailable_registration(client):
    _, headers = await _seed_logged_in_user(client)
    fake = _vtpass_factory.get_fake_singleton()
    real = fake.list_service_plans

    async def _flaky(*, service_id):
        if service_id == "waec-registration":
            raise ProviderTemporaryFailure("vtpass 503")
        return await real(service_id=service_id)

    fake.list_service_plans = _flaky
    r = await client.get("/api/v1/bills/education/products?exam=waec", headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["unavailable_services"] == ["waec-registration"]
    assert {p["service_id"] for p in data["products"]} == {"waec"}


@pytest.mark.asyncio
async def test_products_jamb(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get("/api/v1/bills/education/products?exam=jamb", headers=headers)
    assert r.status_code == 200, r.text
    codes = [p["variation_code"] for p in r.json()["data"]["products"]]
    assert codes == ["utme-mock", "utme-no-mock"]
    assert all(p["max_quantity"] == 1 for p in r.json()["data"]["products"])


@pytest.mark.asyncio
async def test_products_unknown_exam_is_422(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get("/api/v1/bills/education/products?exam=neco", headers=headers)
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_products_flag_picks_by_exam(client, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    monkeypatch.setattr(settings, "BILL_WAEC_ENABLED", False)
    waec = await client.get("/api/v1/bills/education/products?exam=waec", headers=headers)
    jamb = await client.get("/api/v1/bills/education/products?exam=jamb", headers=headers)
    assert waec.status_code == 503
    assert waec.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert jamb.status_code == 200


@pytest.mark.asyncio
async def test_products_catalogue_failure_is_503(client):
    _, headers = await _seed_logged_in_user(client)
    fake = _vtpass_factory.get_fake_singleton()

    async def _down(**kw):
        raise ProviderTemporaryFailure("vtpass network error")

    fake.list_service_plans = _down
    r = await client.get("/api/v1/bills/education/products?exam=jamb", headers=headers)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "VTPASS_UNAVAILABLE"


# ── JAMB validation ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_validate_jamb_returns_candidate_name(client):
    _, headers = await _seed_logged_in_user(client)
    r = await _validate_jamb(client, headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["profile_id"] == PROFILE
    assert data["variation_code"] == "utme-mock"
    assert data["customer_name"]
    assert set(data) == {"profile_id", "variation_code", "customer_name"}


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["12345", "01234567ab", "01234567890", ""])
async def test_validate_jamb_profile_must_be_ten_digits(client, profile):
    _, headers = await _seed_logged_in_user(client)
    r = await _validate_jamb(client, headers, profile=profile)
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_validate_jamb_rejected_profile_is_400(client):
    _, headers = await _seed_logged_in_user(client)
    _vtpass_factory.get_fake_singleton().will_reject_jamb_profile(PROFILE)
    r = await _validate_jamb(client, headers)
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "INVALID_JAMB_PROFILE"
    assert PROFILE not in r.text


@pytest.mark.asyncio
async def test_validate_jamb_provider_down_is_503(client):
    _, headers = await _seed_logged_in_user(client)
    fake = _vtpass_factory.get_fake_singleton()

    async def _down(**kw):
        raise ProviderTemporaryFailure("vtpass 503")

    fake.validate_jamb_profile = _down
    r = await _validate_jamb(client, headers)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "VTPASS_UNAVAILABLE"


@pytest.mark.asyncio
async def test_validate_jamb_flag_off_is_503(client, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    monkeypatch.setattr(settings, "BILL_JAMB_ENABLED", False)
    r = await _validate_jamb(client, headers)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


# ── Purchase: WAEC ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_waec_quantity_two_debits_total_and_response_holds_no_pins(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    user = _fund(db_session)
    pin = await _pin_token(client, headers)
    key = str(uuid4())

    r = await client.post("/api/v1/bills/education", json=_waec(), headers=_hdrs(headers, pin, key))
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert set(data) == {"reference", "status", "amount", "quantity"}
    assert data["status"] == "success"
    assert data["quantity"] == 2
    assert Decimal(data["amount"]) == Decimal("1800.00")
    assert _balance(db_session) == Decimal("48200.00")

    tx = db_session.query(Transaction).filter_by(reference=data["reference"]).one()
    assert tx.type is TransactionType.education
    assert tx.meta["service_id"] == "waec"
    assert tx.meta["quantity"] == 2
    values = [i["value"] for i in tx.meta["delivered_items"]]
    assert len(values) == 2 and tx.user_id == user.id

    # No PIN in the response or in the idempotency cache.
    cached = await client.fake_redis.get(f"idempotency:{user.id}:{key}")
    assert cached is not None
    for v in values:
        assert v not in r.text
        assert v not in cached

    # Replay: same reference, one debit, still no PINs.
    replay = await client.post(
        "/api/v1/bills/education", json=_waec(), headers=_hdrs(headers, pin, key)
    )
    assert replay.status_code == 200
    assert replay.json()["data"]["reference"] == data["reference"]
    assert all(v not in replay.text for v in values)
    assert _balance(db_session) == Decimal("48200.00")
    assert db_session.query(Transaction).filter_by(type=TransactionType.education).count() == 1


@pytest.mark.asyncio
async def test_pins_are_readable_from_transaction_detail(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    r = await client.post("/api/v1/bills/education", json=_waec(), headers=_hdrs(headers, pin))
    ref = r.json()["data"]["reference"]
    d = await client.get(f"/api/v1/transactions/{ref}", headers=headers)
    assert d.status_code == 200, d.text
    meta = d.json()["data"]["meta"]
    assert len(meta["delivered_items"]) == 2
    assert meta["quantity"] == 2


@pytest.mark.asyncio
async def test_waec_registration_purchase(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    listing = await client.get("/api/v1/bills/education/products?exam=waec", headers=headers)
    reg = next(
        p for p in listing.json()["data"]["products"] if p["service_id"] == "waec-registration"
    )
    unit = Decimal(reg["price"])
    r = await client.post(
        "/api/v1/bills/education",
        json=_waec(
            service_id="waec-registration",
            variation_code=reg["variation_code"],
            quantity=1,
            expected_amount=str(unit),
        ),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 200, r.text
    assert Decimal(r.json()["data"]["amount"]) == unit
    assert _balance(db_session) == Decimal("50000.00") - unit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        _waec(quantity=6, expected_amount="5400.00"),
        _waec(quantity=0, expected_amount="0.01"),
        _jamb(quantity=2, expected_amount="15400.00"),
        {k: v for k, v in _jamb().items() if k != "profile_id"},
        _waec(service_id="waec-registration", quantity=2, expected_amount="28900.00"),
        _jamb(profile_id="12345"),
        _jamb(profile_id="01234567ab"),
    ],
    ids=[
        "waec_6",
        "waec_0",
        "jamb_2",
        "jamb_no_profile",
        "registration_2",
        "jamb_short_profile",
        "jamb_non_digit_profile",
    ],
)
async def test_invalid_quantity_or_profile_is_422_no_tx(client, db_session, body):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    before = db_session.query(Transaction).count()
    r = await client.post("/api/v1/bills/education", json=body, headers=_hdrs(headers, pin))
    assert r.status_code == 422, r.text
    assert db_session.query(Transaction).count() == before
    assert _balance(db_session) == Decimal("50000.00")


@pytest.mark.asyncio
async def test_unknown_service_id_is_400_even_when_flags_are_off(client, db_session, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    monkeypatch.setattr(settings, "BILL_WAEC_ENABLED", False)
    r = await client.post(
        "/api/v1/bills/education", json=_waec(service_id="neco"), headers=_hdrs(headers, pin)
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "UNKNOWN_EDUCATION_SERVICE"
    assert _balance(db_session) == Decimal("50000.00")


@pytest.mark.asyncio
async def test_price_changed_409_carries_total_no_tx_no_debit(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    before = db_session.query(Transaction).count()
    r = await client.post(
        "/api/v1/bills/education",
        json=_waec(expected_amount="900.00"),  # the unit price, for quantity 2
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 409, r.text
    err = r.json()["error"]
    assert err["code"] == "PRICE_CHANGED"
    assert err["details"] == {"current_amount": "1800.00"}
    assert db_session.query(Transaction).count() == before
    assert _balance(db_session) == Decimal("50000.00")


@pytest.mark.asyncio
async def test_unknown_product_is_400(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    r = await client.post(
        "/api/v1/bills/education",
        json=_waec(variation_code="nope"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "UNKNOWN_EDUCATION_PRODUCT"
    assert _balance(db_session) == Decimal("50000.00")


@pytest.mark.asyncio
async def test_flag_off_is_503_per_exam_before_any_debit(client, db_session, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    monkeypatch.setattr(settings, "BILL_WAEC_ENABLED", False)

    for body in (
        _waec(),
        _waec(service_id="waec-registration", quantity=1, expected_amount="14450.00"),
    ):
        r = await client.post("/api/v1/bills/education", json=body, headers=_hdrs(headers, pin))
        assert r.status_code == 503, r.text
        assert r.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert _balance(db_session) == Decimal("50000.00")

    # The jamb flag is separate: JAMB gets past the gate (to its own 409).
    r = await client.post("/api/v1/bills/education", json=_jamb(), headers=_hdrs(headers, pin))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "JAMB_VALIDATION_REQUIRED"

    monkeypatch.setattr(settings, "BILL_WAEC_ENABLED", True)
    monkeypatch.setattr(settings, "BILL_JAMB_ENABLED", False)
    r = await client.post("/api/v1/bills/education", json=_jamb(), headers=_hdrs(headers, pin))
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


@pytest.mark.asyncio
async def test_missing_pin_token_and_idempotency_key_rejected(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    r1 = await client.post(
        "/api/v1/bills/education",
        json=_waec(),
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert r1.status_code == 401
    assert r1.json()["error"]["code"] == "PIN_TOKEN_REQUIRED"
    r2 = await client.post(
        "/api/v1/bills/education", json=_waec(), headers={**headers, "X-Pin-Token": pin}
    )
    assert r2.status_code == 400
    assert _balance(db_session) == Decimal("50000.00")


@pytest.mark.asyncio
async def test_failed_provider_refunds_full_total(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()

    async def _reject(**kw):
        raise ProviderPermanentFailure("rejected")

    fake.purchase_education = _reject
    r = await client.post("/api/v1/bills/education", json=_waec(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "failed"
    assert _balance(db_session) == Decimal("50000.00")
    refunds = db_session.query(Transaction).filter_by(type=TransactionType.refund).all()
    assert [x.amount for x in refunds] == [Decimal("1800.00")]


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
    r = await client.post("/api/v1/bills/education", json=_waec(), headers=_hdrs(headers, pin, key))
    assert r.status_code == 503, r.text
    assert r.json()["error"]["code"] == "VTPASS_UNAVAILABLE"
    assert db_session.query(Transaction).count() == before
    assert _balance(db_session) == Decimal("50000.00")

    fake.list_service_plans = real  # key was released: same-key retry works
    r2 = await client.post(
        "/api/v1/bills/education", json=_waec(), headers=_hdrs(headers, pin, key)
    )
    assert r2.status_code == 200, r2.text
    assert _balance(db_session) == Decimal("48200.00")


@pytest.mark.asyncio
async def test_transport_failure_same_key_retry_is_one_debit(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()

    async def _timeout(**kw):
        raise ProviderTemporaryFailure("vtpass network error: ReadTimeout")

    fake.purchase_education = _timeout
    key = str(uuid4())
    r1 = await client.post(
        "/api/v1/bills/education", json=_waec(), headers=_hdrs(headers, pin, key)
    )
    r2 = await client.post(
        "/api/v1/bills/education", json=_waec(), headers=_hdrs(headers, pin, key)
    )
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["data"]["status"] == "processing"
    assert r2.json()["data"]["reference"] == r1.json()["data"]["reference"]
    assert db_session.query(Transaction).filter_by(type=TransactionType.education).count() == 1
    assert _balance(db_session) == Decimal("48200.00")


@pytest.mark.asyncio
async def test_unexpected_error_keeps_key_held(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()

    async def _boom(**kw):
        raise RuntimeError("unexpected")

    fake.purchase_education = _boom
    key = str(uuid4())
    with pytest.raises(RuntimeError):
        await client.post("/api/v1/bills/education", json=_waec(), headers=_hdrs(headers, pin, key))
    r2 = await client.post(
        "/api/v1/bills/education", json=_waec(), headers=_hdrs(headers, pin, key)
    )
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "TX_IN_FLIGHT"
    assert _balance(db_session) == Decimal("48200.00")


# ── Purchase: JAMB ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_jamb_without_validation_409_no_debit_then_ok_after_validation(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    user = _fund(db_session)
    pin = await _pin_token(client, headers)
    key = str(uuid4())
    before = db_session.query(Transaction).count()

    r = await client.post("/api/v1/bills/education", json=_jamb(), headers=_hdrs(headers, pin, key))
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "JAMB_VALIDATION_REQUIRED"
    assert db_session.query(Transaction).count() == before
    assert _balance(db_session) == Decimal("50000.00")

    assert (await _validate_jamb(client, headers)).status_code == 200
    r2 = await client.post(
        "/api/v1/bills/education", json=_jamb(), headers=_hdrs(headers, pin, key)
    )
    assert r2.status_code == 200, r2.text  # the 409 released the key
    data = r2.json()["data"]
    assert data["quantity"] == 1 and Decimal(data["amount"]) == Decimal("7700.00")
    assert _balance(db_session) == Decimal("42300.00")

    tx = db_session.query(Transaction).filter_by(reference=data["reference"]).one()
    assert tx.meta["profile_id"] == PROFILE
    assert tx.meta["customer_name"]
    assert tx.meta["exam"] == "jamb"
    pin_value = tx.meta["delivered_items"][0]["value"]
    assert pin_value not in r2.text
    cached = await client.fake_redis.get(f"idempotency:{user.id}:{key}")
    assert pin_value not in cached


@pytest.mark.asyncio
async def test_jamb_other_profile_409(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    assert (await _validate_jamb(client, headers)).status_code == 200
    r = await client.post(
        "/api/v1/bills/education",
        json=_jamb(profile_id="9999999999"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "JAMB_VALIDATION_REQUIRED"
    assert _balance(db_session) == Decimal("50000.00")


@pytest.mark.asyncio
async def test_jamb_other_variation_than_validated_409(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    assert (await _validate_jamb(client, headers, code="utme-mock")).status_code == 200
    r = await client.post(
        "/api/v1/bills/education",
        json=_jamb(variation_code="utme-no-mock", expected_amount="6200.00"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "JAMB_VALIDATION_REQUIRED"


# ── PIN email ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_pins_email_sent_and_push_has_no_pins(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    emails_before = len(_fake_email_singleton.sent)
    pushes_before = len(_fake_push_singleton.sent)

    r = await client.post("/api/v1/bills/education", json=_waec(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    tx = db_session.query(Transaction).filter_by(reference=r.json()["data"]["reference"]).one()
    values = [i["value"] for i in tx.meta["delivered_items"]]

    pushes = _fake_push_singleton.sent[pushes_before:]
    assert [p.data.get("event") for p in pushes] == ["education_pins_delivered"]
    for p in pushes:
        for v in values:
            assert v not in p.body and v not in p.title
            assert v not in json.dumps(p.data)

    emails = _fake_email_singleton.sent[emails_before:]
    pin_mail = [e for e in emails if "PIN" in e.subject]
    assert len(pin_mail) == 1
    for v in values:
        assert v in pin_mail[0].code_or_body
        assert v not in pin_mail[0].subject
    assert not any("on its way" in e.subject for e in emails)


async def test_unverified_email_user_buys_gets_push_not_email(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    user = _fund(db_session)
    pin = await _pin_token(client, headers)
    user.email_verified = False  # a real address, but not verified
    db_session.commit()
    emails_before = len(_fake_email_singleton.sent)
    pushes_before = len(_fake_push_singleton.sent)

    r = await client.post("/api/v1/bills/education", json=_waec(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "success"
    assert _balance(db_session) == Decimal("48200.00")
    tx = db_session.query(Transaction).filter_by(reference=r.json()["data"]["reference"]).one()
    values = [i["value"] for i in tx.meta["delivered_items"]]
    assert len(values) == 2  # PINs wait in the transaction detail
    assert len(_fake_email_singleton.sent) == emails_before
    pushes = _fake_push_singleton.sent[pushes_before:]
    assert [p.data.get("event") for p in pushes] == ["education_pins_delivered"]
    for p in pushes:
        assert "on its way" not in p.body
        assert all(v not in p.body and v not in p.title for v in values)


@pytest.mark.asyncio
async def test_unverified_email_reconcile_delivery_sends_no_email(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    user = _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()

    async def _timeout(**kw):
        raise ProviderTemporaryFailure("vtpass network error: ReadTimeout")

    fake.purchase_education = _timeout
    r = await client.post("/api/v1/bills/education", json=_waec(), headers=_hdrs(headers, pin))
    tx = db_session.query(Transaction).filter_by(reference=r.json()["data"]["reference"]).one()
    user.email_verified = False
    db_session.commit()

    cap = json.loads((CAPTURES / "waec_quantity_2_requery.json").read_text())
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
    assert len(_fake_email_singleton.sent) == emails_before
    assert [p.data.get("event") for p in _fake_push_singleton.sent[pushes_before:]] == [
        "education_pins_delivered"
    ]
    db_session.refresh(tx)
    assert len(tx.meta["delivered_items"]) == 3


@pytest.mark.asyncio
async def test_no_items_falls_back_to_generic_bill_success(client, db_session, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()

    class _Drop(dict):
        def __setitem__(self, k, v):  # fake hands out no PINs
            pass

    monkeypatch.setattr(fake, "_education_raw", _Drop())
    pushes_before = len(_fake_push_singleton.sent)
    r = await client.post("/api/v1/bills/education", json=_waec(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    tx = db_session.query(Transaction).filter_by(reference=r.json()["data"]["reference"]).one()
    assert tx.meta["delivery_issue"] == "items_missing"
    events = [p.data.get("event") for p in _fake_push_singleton.sent[pushes_before:]]
    assert events == ["bill_success"]


@pytest.mark.asyncio
async def test_notification_logs_never_hold_the_pins(db_session):
    user = User(
        email="edulog@test.co",
        phone="+2348011118888",
        full_name="Log User",
        password_hash="x",
    )
    db_session.add(user)
    db_session.commit()
    secrets = ["SECRET-PIN-AAA-111", "SECRET-PIN-BBB-222"]
    svc = NotificationService(
        email_client=_test_email_client,
        push_client=_fake_push_singleton,
        db=db_session,
    )
    ctx = build_education_pins_context(
        items=[
            {"kind": "pin", "value": secrets[0], "serial": "SER-1"},
            {"kind": "pin", "value": secrets[1], "serial": "SER-2"},
        ],
        plan_name="WAEC Result Checker PIN",
        quantity=2,
        amount=Decimal("1800.00"),
        reference="TMP-EDU-LOG",
        when="now",
    )
    _test_email_client.sent.clear()
    await svc.dispatch(
        user_id=str(user.id),
        user_email=user.email,
        event=NotificationEvent.education_pins_delivered,
        context=ctx,
    )
    assert all(s in _test_email_client.sent[0].code_or_body for s in secrets)
    rows = db_session.query(NotificationLog).filter_by(user_id=user.id).all()
    assert rows
    for row in rows:
        dumped = json.dumps(
            {c.name: str(getattr(row, c.name)) for c in NotificationLog.__table__.columns}
        )
        assert not any(s in dumped for s in secrets)
        assert "SER-1" not in dumped


@pytest.mark.asyncio
async def test_reconcile_delivered_waec_sends_pins_email(client, db_session):
    """Purchase times out (tx processing); the later result goes through
    apply_provider_result and the PIN email still goes out. Uses the real
    sandbox capture (3 cards for quantity 2)."""
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    fake = _vtpass_factory.get_fake_singleton()

    async def _timeout(**kw):
        raise ProviderTemporaryFailure("vtpass network error: ReadTimeout")

    fake.purchase_education = _timeout
    r = await client.post("/api/v1/bills/education", json=_waec(), headers=_hdrs(headers, pin))
    assert r.json()["data"]["status"] == "processing"
    tx = db_session.query(Transaction).filter_by(reference=r.json()["data"]["reference"]).one()

    cap = json.loads((CAPTURES / "waec_quantity_2_requery.json").read_text())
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
    assert any("PLACEHOLDER-PIN" in e.code_or_body for e in new)
    assert [p.data.get("event") for p in _fake_push_singleton.sent[pushes_before:]] == [
        "education_pins_delivered"
    ]
