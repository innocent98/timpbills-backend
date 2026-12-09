"""API tests for POST /bills/gift-cards (wallet purchase via Sogo). Money path."""

from datetime import date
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
from app.integrations.sogo.errors import SogoPermanentError
from app.services.token_store import RedisTokenStore

import tests.e2e.test_auth_full_flows as _e2e_mod
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

_test_email_client = FakeEmailClient()
URL = "/api/v1/bills/betting"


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
def _betting_on(monkeypatch):
    monkeypatch.setattr(settings, "BILL_BETTING_ENABLED", True)
    monkeypatch.setattr(settings, "BETTING_MIN_ACCOUNT_AGE_HOURS", 0)
    monkeypatch.setattr(settings, "BETTING_ALLOWED_PROVIDERS", "")
    monkeypatch.setattr("app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: None)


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


def _fund(db, *, amount=Decimal("100000.00"), dob=date(1990, 1, 1)) -> User:
    user = db.query(User).filter(User.email == "e@e.co").one()
    user.date_of_birth = dob
    wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
    if wallet is None:
        wallet = Wallet(user_id=user.id, balance=amount, balance_cap=Decimal("500000.00"))
        db.add(wallet)
    else:
        wallet.balance = amount
        wallet.balance_cap = Decimal("500000.00")
    db.commit()
    return user


def _balance(db) -> Decimal:
    db.expire_all()
    user = db.query(User).filter(User.email == "e@e.co").one()
    return db.query(Wallet).filter(Wallet.user_id == user.id).one().balance


ACCT = "12345678"


def _body(**over) -> dict:
    return {
        "provider": "bet9ja",
        "account_id": ACCT,
        "amount": "1000",
        "expected_amount": "1000",
        **over,
    }


def _hdrs(headers, pin, key=None) -> dict:
    return {**headers, "X-Pin-Token": pin, "Idempotency-Key": key or str(uuid4())}


def _txs(db):
    db.expire_all()
    return db.query(Transaction).filter_by(type=TransactionType.betting_funding).all()


async def _verify(client, headers, provider="bet9ja", account_id=ACCT):
    return await client.post(
        f"{URL}/verify", json={"provider": provider, "account_id": account_id}, headers=headers
    )


async def _ready(client, db, **fund_kw):
    _, headers = await _seed_logged_in_user(client)
    _fund(db, **fund_kw)
    pin = await _pin_token(client, headers)
    r = await _verify(client, headers)
    assert r.status_code == 200, r.text
    return headers, pin


# ── catalogue ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_providers_featured_first_and_all_14(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(f"{URL}/providers", headers=headers)
    assert r.status_code == 200, r.text
    providers = r.json()["data"]["providers"]
    assert len(providers) == 14
    assert [p["slug"] for p in providers[:6]] == [
        "bet9ja",
        "sportybet",
        "betking",
        "1xbet",
        "nairabet",
        "betway",
    ]
    assert providers[0] == {"slug": "bet9ja", "name": "Bet9ja", "init": "BE"}
    assert "msport" not in {p["slug"] for p in providers}


@pytest.mark.asyncio
async def test_providers_allow_list_hides_others(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "BETTING_ALLOWED_PROVIDERS", "bet9ja,betway")
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(f"{URL}/providers", headers=headers)
    assert [p["slug"] for p in r.json()["data"]["providers"]] == ["bet9ja", "betway"]


@pytest.mark.asyncio
async def test_config_contract(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(f"{URL}/config", headers=headers)
    d = r.json()["data"]
    assert d["min_amount"] == "100"
    assert d["max_amount"] == "50000"
    assert d["quick_amounts"] == [500, 1000, 2000, 5000]
    assert d["fee"] == "0"
    assert d["age_notice"] == "18+"
    assert d["play_note"]


@pytest.mark.asyncio
async def test_flag_off_404_or_unavailable(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "BILL_BETTING_ENABLED", False)
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(f"{URL}/providers", headers=headers)
    assert r.status_code in (403, 404, 503)


# ── verify ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_verify_returns_name_and_caches(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    r = await _verify(client, headers)
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["account_name"] == "Sandbox Account"
    assert d["provider"] == "bet9ja"
    assert d["min_amount"] == "100"
    await _verify(client, headers)
    assert len(get_fake_sogo().bet_verify_calls) == 1  # second answer from cache


@pytest.mark.asyncio
async def test_verify_unknown_provider(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    r = await _verify(client, headers, provider="msport")
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "UNKNOWN_BETTING_PROVIDER"


@pytest.mark.asyncio
async def test_verify_bad_shape(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    r = await _verify(client, headers, account_id="12 34;")
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "BETTING_ACCOUNT_INVALID"
    assert get_fake_sogo().bet_verify_calls == []


@pytest.mark.asyncio
async def test_verify_sogo_cannot_find_account(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    r = await _verify(client, headers, account_id="55550000")
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "BETTING_ACCOUNT_INVALID"


@pytest.mark.asyncio
async def test_verify_underage_and_missing_dob(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session, dob=date.today().replace(year=date.today().year - 17))
    r = await _verify(client, headers)
    assert r.status_code == 422
    assert r.json()["error"]["details"]["reason"] == "underage"
    _fund(db_session, dob=None)
    r = await _verify(client, headers)
    assert r.json()["error"]["details"]["reason"] == "dob_missing"
    assert get_fake_sogo().bet_verify_calls == []


@pytest.mark.asyncio
async def test_verify_refused_for_new_account(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "BETTING_MIN_ACCOUNT_AGE_HOURS", 24)
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    r = await _verify(client, headers)
    assert r.status_code == 422
    assert r.json()["error"]["details"]["reason"] == "account_age"
    assert get_fake_sogo().bet_verify_calls == []


@pytest.mark.asyncio
async def test_dob_locked_after_kyc(client, db_session):
    from app.db.models.user import KycLevel

    _, headers = await _seed_logged_in_user(client)
    user = _fund(db_session, dob=date(2015, 1, 1))
    new = {"date_of_birth": "1990-01-01"}
    user.kyc_level = KycLevel.tier_1
    db_session.commit()
    r = await client.patch("/api/v1/auth/me", json=new, headers=headers)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "DATE_OF_BIRTH_LOCKED"
    # before verification it can still be set, and an unchanged value is fine
    user.kyc_level = KycLevel.tier_0
    db_session.commit()
    r = await client.patch("/api/v1/auth/me", json=new, headers=headers)
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_services_list_hides_betting_for_minor(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    r = await client.get("/api/v1/bills/services", headers=headers)
    assert "betting" in r.json()["data"]["enabled"]
    _fund(db_session, dob=date.today().replace(year=date.today().year - 16))
    r = await client.get("/api/v1/bills/services", headers=headers)
    assert "betting" not in r.json()["data"]["enabled"]


# ── purchase ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_purchase_debits_and_stays_processing(client, db_session):
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["status"] == "processing"
    assert d["amount"] == "1000.00"
    assert d["fee"] == "0.00"
    assert d["provider_name"] == "Bet9ja"
    assert d["account_id_masked"] == "****5678"
    assert d["account_name"] == "Sandbox Account"
    (tx,) = _txs(db_session)
    assert d["reference"] == tx.reference
    assert tx.status is TransactionStatus.processing
    assert _balance(db_session) == Decimal("99000.00")
    (call,) = get_fake_sogo().bet_fund_calls
    assert call["amount"] == Decimal("1000")
    assert call["account_id"] == ACCT
    assert call["idempotency_key"] == sogo_idempotency_key(tx.reference)
    assert tx.meta["sogo_idempotency_key"] == sogo_idempotency_key(tx.reference)
    assert tx.meta["service_id"] == "betting"
    assert tx.meta["bet_provider"] == "bet9ja"
    assert tx.meta["sogo_reference"].startswith("BILL")


@pytest.mark.asyncio
async def test_purchase_requires_verification(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _fund(db_session)
    pin = await _pin_token(client, headers)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "BETTING_ACCOUNT_NOT_VERIFIED"
    assert _txs(db_session) == []
    assert get_fake_sogo().bet_fund_calls == []


@pytest.mark.asyncio
async def test_purchase_verification_is_per_account(client, db_session):
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(account_id="87654321"), headers=_hdrs(headers, pin))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "BETTING_ACCOUNT_NOT_VERIFIED"


@pytest.mark.asyncio
async def test_purchase_requires_pin_token(client, db_session):
    headers, _ = await _ready(client, db_session)
    r = await client.post(URL, json=_body(), headers={**headers, "Idempotency-Key": str(uuid4())})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "PIN_TOKEN_REQUIRED"


@pytest.mark.asyncio
async def test_purchase_total_mismatch_no_tx(client, db_session):
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(expected_amount="900"), headers=_hdrs(headers, pin))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "PRICE_CHANGED"
    assert r.json()["error"]["details"]["current_amount"] == "1000.00"
    assert _txs(db_session) == []
    assert get_fake_sogo().bet_fund_calls == []


@pytest.mark.asyncio
async def test_purchase_insufficient_balance_no_sogo_call(client, db_session):
    headers, pin = await _ready(client, db_session, amount=Decimal("500.00"))
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 402
    assert r.json()["error"]["code"] == "INSUFFICIENT_BALANCE"
    assert get_fake_sogo().bet_fund_calls == []
    assert _balance(db_session) == Decimal("500.00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("amount", "reason"),
    [("50", "min_amount"), ("50001", "per_tx")],
)
async def test_purchase_amount_bounds(client, db_session, amount, reason):
    headers, pin = await _ready(client, db_session, amount=Decimal("200000.00"))
    r = await client.post(
        URL, json=_body(amount=amount, expected_amount=amount), headers=_hdrs(headers, pin)
    )
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "BETTING_LIMIT"
    assert err["details"]["reason"] == reason
    assert get_fake_sogo().bet_fund_calls == []


@pytest.mark.asyncio
async def test_purchase_fractional_amount_rejected(client, db_session):
    headers, pin = await _ready(client, db_session)
    r = await client.post(
        URL, json=_body(amount="1000.50", expected_amount="1000.50"), headers=_hdrs(headers, pin)
    )
    assert r.status_code == 422
    assert get_fake_sogo().bet_fund_calls == []


@pytest.mark.asyncio
async def test_purchase_new_account_blocked_24h(client, db_session, monkeypatch):
    headers, pin = await _ready(client, db_session)  # verified while the rule was off
    monkeypatch.setattr(settings, "BETTING_MIN_ACCOUNT_AGE_HOURS", 24)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 422
    assert r.json()["error"]["details"]["reason"] == "account_age"


@pytest.mark.asyncio
async def test_purchase_daily_amount_limit(client, db_session):
    headers, pin = await _ready(client, db_session, amount=Decimal("300000.00"))
    for _ in range(2):
        r = await client.post(
            URL,
            json=_body(amount="50000", expected_amount="50000"),
            headers=_hdrs(headers, pin),
        )
        assert r.status_code == 200, r.text
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 422
    assert r.json()["error"]["details"]["reason"] == "daily_amount"
    assert len(get_fake_sogo().bet_fund_calls) == 2


@pytest.mark.asyncio
async def test_purchase_daily_count_limit(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "BETTING_DAILY_MAX_COUNT", 2)
    headers, pin = await _ready(client, db_session)
    for _ in range(2):
        r = await client.post(
            URL, json=_body(amount="100", expected_amount="100"), headers=_hdrs(headers, pin)
        )
        assert r.status_code == 200, r.text
    r = await client.post(
        URL, json=_body(amount="100", expected_amount="100"), headers=_hdrs(headers, pin)
    )
    assert r.status_code == 422
    assert r.json()["error"]["details"]["reason"] == "daily_count"


@pytest.mark.asyncio
async def test_purchase_counts_toward_shared_daily_outbound_total(client, db_session, monkeypatch):
    from app.services import outbound_limit_service as ols

    assert TransactionType.betting_funding in ols.COUNTED_TYPES


@pytest.mark.asyncio
async def test_purchase_same_idempotency_key_replays(client, db_session):
    headers, pin = await _ready(client, db_session)
    key = str(uuid4())
    r1 = await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    r2 = await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["data"]["reference"] == r2.json()["data"]["reference"]
    assert len(_txs(db_session)) == 1
    assert len(get_fake_sogo().bet_fund_calls) == 1


@pytest.mark.asyncio
async def test_purchase_concurrent_lock_409(client, db_session):
    headers, pin = await _ready(client, db_session)
    user = db_session.query(User).filter(User.email == "e@e.co").one()
    await client.fake_redis.set(f"betting:purchase_lock:{user.id}", "other", ex=60)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "BETTING_PURCHASE_IN_PROGRESS"
    assert _txs(db_session) == []


@pytest.mark.asyncio
async def test_purchase_lock_released_after_success(client, db_session):
    headers, pin = await _ready(client, db_session)
    await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    user = db_session.query(User).filter(User.email == "e@e.co").one()
    assert await client.fake_redis.get(f"betting:purchase_lock:{user.id}") is None


@pytest.mark.asyncio
async def test_purchase_sogo_rejects_permanently_refunds(client, db_session):
    headers, pin = await _ready(client, db_session)
    get_fake_sogo().bet_fund_raises = SogoPermanentError("invalid_account", 422)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "failed"
    db_session.expire_all()
    (tx,) = _txs(db_session)
    assert tx.status is TransactionStatus.failed
    assert _balance(db_session) == Decimal("100000.00")


@pytest.mark.asyncio
async def test_purchase_sogo_timeout_stays_processing_no_refund(client, db_session):
    from app.integrations.sogo.errors import SogoTemporaryError

    headers, pin = await _ready(client, db_session)
    get_fake_sogo().bet_fund_raises = SogoTemporaryError(None, 0)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "processing"
    (tx,) = _txs(db_session)
    assert tx.status is TransactionStatus.processing
    assert tx.meta["sogo_idempotency_key"] == sogo_idempotency_key(tx.reference)
    assert _balance(db_session) == Decimal("99000.00")  # held, swept later
    assert db_session.query(Transaction).filter_by(type=TransactionType.refund).count() == 0


@pytest.mark.asyncio
async def test_purchase_shared_account_flagged_not_blocked(client, db_session):
    from app.utils.references import new_transaction_reference
    from app.services.betting_service import account_fingerprint

    headers, pin = await _ready(client, db_session)
    fp = account_fingerprint("bet9ja", ACCT)
    for i in range(2):  # two OTHER users funded the same account today
        other = User(
            id=uuid4(),
            email=f"o{i}@t.co",
            phone=f"+23480000000{i}",
            full_name="O",
            password_hash="x",
            is_active=True,
        )
        db_session.add(other)
        db_session.flush()
        db_session.add(
            Transaction(
                user_id=other.id,
                reference=new_transaction_reference(user_id=str(other.id)),
                type=TransactionType.betting_funding,
                status=TransactionStatus.success,
                amount=Decimal("500"),
                fee=Decimal("0"),
                meta={"account_fp": fp},
            )
        )
    db_session.commit()
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    mine = [t for t in _txs(db_session) if t.meta.get("bet_provider")]
    assert mine[0].meta["aml_flags"] == ["shared_betting_account"]
    assert "aml_flags" not in str(r.json())  # never tipped off to the customer


@pytest.mark.asyncio
async def test_recent_lists_distinct_accounts(client, db_session):
    headers, pin = await _ready(client, db_session)
    for _ in range(2):
        await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    r = await client.get(f"{URL}/recent", headers=headers)
    assert r.json()["data"]["recent"] == [
        {
            "provider": "bet9ja",
            "provider_name": "Bet9ja",
            "account_id": ACCT,
            "account_name": "Sandbox Account",
        }
    ]
