from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport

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
    r = await client.post(
        "/api/v1/auth/pin/verify", json={"pin": "8527"}, headers=headers
    )
    assert r.status_code == 200, r.text
    return r.json()["data"]["pin_token"]


@pytest.mark.asyncio
async def test_fund_wallet_happy_path(client):
    _, headers = await _seed_logged_in_user(client)
    pin_token = await _pin_token(client, headers)

    key = str(uuid4())
    r = await client.post(
        "/api/v1/wallet/fund",
        json={"amount": "5000.00"},
        headers={
            **headers,
            "X-Pin-Token": pin_token,
            "Idempotency-Key": key,
        },
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    # Reference format is VTPass-compliant: 12 numeric YYYYMMDDHHMI, then
    # the "TMP" marker, then user-short + ULID. See app/utils/references.py.
    import re
    assert re.match(r"^\d{12}TMP[a-z0-9]{6}[0-9A-HJKMNP-TV-Z]{10,}$", data["reference"])
    assert "authorization_url" in data
    from app.api.deps import _fake_paystack_singleton as fps
    assert fps.initialized[-1][0] == data["reference"]


@pytest.mark.asyncio
async def test_fund_wallet_charges_exact_amount_and_absorbs_fee(client, db_session):
    """Card-fee absorption (2026-09-15): Timpbills eats the Paystack card fee.

    The user is charged EXACTLY the amount they entered (no fee added on
    top), the response reports fee == 0, and the created transaction row
    carries fee == 0. Regression guard against re-introducing the old
    amount+fee pass-through gross.
    """
    from decimal import Decimal
    from app.db.models.transaction import Transaction

    _, headers = await _seed_logged_in_user(client)
    pin_token = await _pin_token(client, headers)

    r = await client.post(
        "/api/v1/wallet/fund",
        json={"amount": "5000.00"},
        headers={
            **headers,
            "X-Pin-Token": pin_token,
            "Idempotency-Key": str(uuid4()),
        },
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["amount"] == "5000.00"
    assert data["fee"] == "0.00"

    # Paystack was asked to charge exactly the entered amount, in kobo,
    # with NO fee added on top.
    from app.api.deps import _fake_paystack_singleton as fps
    assert fps.initialized[-1] == (data["reference"], 500000)

    # The persisted transaction records zero fee.
    tx = (
        db_session.query(Transaction)
        .filter(Transaction.reference == data["reference"])
        .one()
    )
    assert tx.fee == Decimal("0.00")
    assert tx.amount == Decimal("5000.00")


@pytest.mark.asyncio
async def test_fund_wallet_below_minimum_returns_422_without_touching_paystack(client):
    """Server-side minimum funding gate. An amount below
    settings.WALLET_MIN_FUND_NAIRA is refused with 422 AMOUNT_TOO_LOW
    BEFORE any idempotency slot is acquired and BEFORE Paystack is called.

    Verifies two things beyond the status code:
      1. Paystack.initialize was never invoked (no checkout session created).
      2. No idempotency slot leaked — reusing the SAME key with a valid
         amount still succeeds (a leaked in-flight slot would 409).
    """
    from app.api.deps import _fake_paystack_singleton as fps
    from app.core.config import settings

    _, headers = await _seed_logged_in_user(client)
    pin_token = await _pin_token(client, headers)

    key = str(uuid4())
    too_low = str(settings.WALLET_MIN_FUND_NAIRA - 1)
    r = await client.post(
        "/api/v1/wallet/fund",
        json={"amount": too_low},
        headers={**headers, "X-Pin-Token": pin_token, "Idempotency-Key": key},
    )
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == "AMOUNT_TOO_LOW"
    # Paystack was never called for the rejected request.
    assert fps.initialized == []

    # No idempotency slot leaked: the same key + a valid amount still works.
    r2 = await client.post(
        "/api/v1/wallet/fund",
        json={"amount": str(settings.WALLET_MIN_FUND_NAIRA)},
        headers={**headers, "X-Pin-Token": pin_token, "Idempotency-Key": key},
    )
    assert r2.status_code == 200, r2.text


@pytest.mark.asyncio
async def test_fund_wallet_requires_pin_token(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.post(
        "/api/v1/wallet/fund",
        json={"amount": "1000.00"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "PIN_TOKEN_REQUIRED"


@pytest.mark.asyncio
async def test_fund_wallet_requires_idempotency_key(client):
    _, headers = await _seed_logged_in_user(client)
    pin_token = await _pin_token(client, headers)
    r = await client.post(
        "/api/v1/wallet/fund",
        json={"amount": "1000.00"},
        headers={**headers, "X-Pin-Token": pin_token},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


@pytest.mark.asyncio
async def test_fund_wallet_replay_returns_same_response(client):
    _, headers = await _seed_logged_in_user(client)
    pin_token = await _pin_token(client, headers)
    key = str(uuid4())
    hdrs = {**headers, "X-Pin-Token": pin_token, "Idempotency-Key": key}
    r1 = await client.post("/api/v1/wallet/fund", json={"amount": "1000.00"}, headers=hdrs)
    r2 = await client.post("/api/v1/wallet/fund", json={"amount": "1000.00"}, headers=hdrs)
    assert r1.json() == r2.json()


@pytest.mark.asyncio
async def test_fund_wallet_key_reuse_with_different_body_conflicts(client):
    _, headers = await _seed_logged_in_user(client)
    pin_token = await _pin_token(client, headers)
    key = str(uuid4())
    hdrs = {**headers, "X-Pin-Token": pin_token, "Idempotency-Key": key}
    await client.post("/api/v1/wallet/fund", json={"amount": "1000.00"}, headers=hdrs)
    r2 = await client.post("/api/v1/wallet/fund", json={"amount": "2000.00"}, headers=hdrs)
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"


@pytest.mark.asyncio
async def test_fund_wallet_over_kyc_cap_returns_422_preflight(client, db_session):
    """S3C-P4b — server-side pre-flight KYC gate. An amount that would
    push balance past the tier cap is rejected BEFORE Paystack is
    called. Response body carries `remaining_headroom` so the client
    can show an "Upgrade KYC" CTA. Without this, the user would be
    sent through Paystack checkout only for the charge.success webhook
    to fail on credit — their money held at Paystack meanwhile."""
    from decimal import Decimal
    from app.db.models.user import User
    from app.db.models.wallet import Wallet

    _, headers = await _seed_logged_in_user(client)
    pin_token = await _pin_token(client, headers)

    # Tier-0 user (₦200k cap since 2026-12; the stored ₦50k is stale) with ₦196k in.
    user_row = db_session.query(User).filter(User.email == "e@e.co").one()
    wallet = db_session.query(Wallet).filter(Wallet.user_id == user_row.id).first()
    if wallet is None:
        wallet = Wallet(
            user_id=user_row.id,
            balance=Decimal("196000.00"),
            balance_cap=Decimal("50000.00"),  # stale stored cap
        )
        db_session.add(wallet)
    else:
        wallet.balance = Decimal("196000.00")
        wallet.balance_cap = Decimal("50000.00")  # stale stored cap
    db_session.commit()

    # Ask to fund ₦5000: cap ₦200000, current ₦196000, headroom ₦4000.
    r = await client.post(
        "/api/v1/wallet/fund",
        json={"amount": "5000.00"},
        headers={
            **headers,
            "X-Pin-Token": pin_token,
            "Idempotency-Key": str(uuid4()),
        },
    )
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "KYC_LIMIT_EXCEEDED"
    assert err["details"]["remaining_headroom"] == "4000.00"
    assert err["details"]["balance_cap"] == "200000.00"


@pytest.mark.asyncio
async def test_fund_wallet_exactly_at_cap_edge_is_accepted(client, db_session):
    """Complement to the 422 test — exactly hitting the cap
    (projected == cap) is accepted. Pre-flight uses `>` not `>=`."""
    from decimal import Decimal
    from app.db.models.user import User
    from app.db.models.wallet import Wallet

    _, headers = await _seed_logged_in_user(client)
    pin_token = await _pin_token(client, headers)

    user_row = db_session.query(User).filter(User.email == "e@e.co").one()
    wallet = db_session.query(Wallet).filter(Wallet.user_id == user_row.id).first()
    if wallet is None:
        wallet = Wallet(
            user_id=user_row.id,
            balance=Decimal("196000.00"),
            balance_cap=Decimal("50000.00"),  # stale stored cap
        )
        db_session.add(wallet)
    else:
        wallet.balance = Decimal("196000.00")
        wallet.balance_cap = Decimal("50000.00")  # stale stored cap
    db_session.commit()

    # Exactly ₦4000 = ₦200000 - ₦196000: lands right at cap.
    r = await client.post(
        "/api/v1/wallet/fund",
        json={"amount": "4000.00"},
        headers={
            **headers,
            "X-Pin-Token": pin_token,
            "Idempotency-Key": str(uuid4()),
        },
    )
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_fund_preflight_uses_the_live_tier_cap_not_the_stored_one(client, db_session):
    """Tier limits 2026-12: tier 1 now caps at 200k. A wallet whose stored cap is
    still the old 300k must be refused before Paystack, or the charge.success
    credit (which re-reads the live cap) would 422 and Paystack would retry."""
    from decimal import Decimal
    from app.db.models.user import KycLevel, User
    from app.db.models.wallet import Wallet

    _, headers = await _seed_logged_in_user(client)
    pin_token = await _pin_token(client, headers)
    user_row = db_session.query(User).filter(User.email == "e@e.co").one()
    user_row.kyc_level = KycLevel.tier_1
    wallet = db_session.query(Wallet).filter(Wallet.user_id == user_row.id).first()
    if wallet is None:
        wallet = Wallet(user_id=user_row.id)
        db_session.add(wallet)
    wallet.balance = Decimal("150000.00")
    wallet.balance_cap = Decimal("300000.00")  # stale: last credit was before the cut
    db_session.commit()
    r = await client.post(
        "/api/v1/wallet/fund", json={"amount": "60000.00"},
        headers={**headers, "X-Pin-Token": pin_token, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "KYC_LIMIT_EXCEEDED"
    assert err["details"] == {"remaining_headroom": "50000.00", "balance_cap": "200000.00"}
    w = await client.get("/api/v1/wallet", headers=headers)
    assert w.json()["data"]["balance_cap"] in ("200000.00", "200000")


@pytest.mark.asyncio
async def test_fund_wallet_facts_carry_the_callers_device_and_ip(client, db_session):
    """AML Task 6a: the facts row of a request-created transaction records the
    app's X-Device-Id, the client ip and build; the user_devices row exists."""
    from app.db.models.transaction import Transaction
    from app.db.models.transaction_fact import TransactionFact
    from app.db.models.user_device import UserDevice

    user, headers = await _seed_logged_in_user(client)
    device = str(uuid4())
    headers = {
        **headers,
        "X-Device-Id": device,
        "X-App-Version": "1.2.8+11",
        "X-App-Platform": "ios",
    }
    pin_token = await _pin_token(client, headers)
    r = await client.post(
        "/api/v1/wallet/fund",
        json={"amount": "5000.00"},
        headers={**headers, "X-Pin-Token": pin_token, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 200, r.text
    db_session.expire_all()
    tx = db_session.query(Transaction).filter_by(reference=r.json()["data"]["reference"]).one()
    f = db_session.query(TransactionFact).filter_by(transaction_id=tx.id).one()
    assert (f.direction, f.device_id, f.app_build, f.app_platform) == ("in", device, 11, "ios")
    assert f.ip_address
    dev = db_session.query(UserDevice).filter_by(device_id=device).one()
    assert dev.user_id == tx.user_id
