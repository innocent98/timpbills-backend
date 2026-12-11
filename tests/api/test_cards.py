"""API: /cards eligibility, create (202, fee once per Idempotency-Key), ownership."""

import json
from decimal import Decimal
from uuid import UUID, uuid4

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
async def test_flag_off_without_a_card_shows_none_and_creates_none(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _anchor_user(db_session)
    r = await client.get(URL, headers=headers)
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["enabled"] is False and d["eligible"] is False
    assert d["reasons"][0] == "cards_disabled"
    assert d["card"] is None
    pin = await _pin(client, headers)
    r = await client.post(
        URL, headers={**headers, "X-Pin-Token": pin, "Idempotency-Key": str(uuid4())}
    )
    assert r.status_code == 403 and r.json()["error"]["code"] == "FEATURE_DISABLED"
    assert db_session.query(Card).count() == 0


@pytest.mark.asyncio
async def test_flag_off_with_a_card_still_lists_and_reads_it(client, db_session):
    _, h, card_id = await _card(client, db_session)
    db_session.query(AppSetting).filter_by(key="cards_enabled").update({"value": "false"})
    db_session.commit()
    r = await client.get(URL, headers=h)
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["enabled"] is False and d["eligible"] is False
    assert d["card"]["id"] == card_id and d["card"]["status"] == "active"
    r = await client.get(f"{URL}/{card_id}", headers=h)
    assert r.status_code == 200 and r.json()["data"]["balance"] == "0.00"
    _no_card_data(r.json())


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


# ── Task C4: add money and move it back ─────────────────────────────────────


async def _card(client, db, balance="20000.00"):
    """A logged in tier 2 user with an active card. Returns (user, headers, card id)."""
    _, headers = await _seed_logged_in_user(client)
    user = _anchor_user(db, balance=balance)
    _enable(db)
    pin = await _pin(client, headers)
    headers = {**headers, "X-Pin-Token": pin}
    r = await client.post(URL, headers={**headers, "Idempotency-Key": str(uuid4())})
    assert r.status_code == 202, r.text
    return user, headers, r.json()["data"]["id"]


@pytest.fixture
def _quiet(monkeypatch):
    from app.services import card_funding_service as cfs

    monkeypatch.setattr(cfs, "_notify", lambda *a, **k: None)


@pytest.mark.asyncio
async def test_fund_is_202_completed_and_idempotent(client, db_session, _quiet):
    user, h, card_id = await _card(client, db_session)
    h = {**h, "Idempotency-Key": str(uuid4())}
    r1 = await client.post(f"{URL}/{card_id}/fund", json={"amount": "5000"}, headers=h)
    assert r1.status_code == 202, r1.text
    data = r1.json()["data"]
    assert data["transfer"]["status"] == "completed"
    assert data["transfer"]["direction"] == "fund" and data["transfer"]["amount"] == "5000.00"
    assert data["card"]["balance"] == "5000.00"
    assert data["card"]["monthly_funding_left"] == "195000.00"
    _no_card_data(r1.json())
    r2 = await client.post(f"{URL}/{card_id}/fund", json={"amount": "5000"}, headers=h)
    assert r2.status_code == 202 and r2.json()["data"] == data
    db_session.expire_all()
    w = db_session.query(Wallet).filter_by(user_id=user.id).one()
    assert w.balance == Decimal("14000.00")  # 20,000 less the fee less 5,000, once


@pytest.mark.asyncio
async def test_fund_needs_pin_token(client, db_session, _quiet):
    _, h, card_id = await _card(client, db_session)
    h = {k: v for k, v in h.items() if k != "X-Pin-Token"}
    r = await client.post(
        f"{URL}/{card_id}/fund",
        json={"amount": "5000"},
        headers={**h, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code in (401, 403)


@pytest.mark.asyncio
async def test_fund_failed_is_422_and_moves_nothing(client, db_session, _quiet):
    user, h, card_id = await _card(client, db_session)
    get_fake_anchor().card_transfer_outcome("FAILED", "SYSTEM_ERROR")
    r = await client.post(
        f"{URL}/{card_id}/fund",
        json={"amount": "5000"},
        headers={**h, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "CARD_FUNDING_FAILED"
    assert r.json()["error"]["message"] == (
        "We could not add money to your card. Nothing left your balance."
    )
    db_session.expire_all()
    assert db_session.query(Wallet).filter_by(user_id=user.id).one().balance == Decimal("19000.00")


@pytest.mark.asyncio
async def test_fund_errors_have_codes(client, db_session, _quiet):
    _, h, card_id = await _card(client, db_session)

    async def post(amount):
        return await client.post(
            f"{URL}/{card_id}/fund",
            json={"amount": amount},
            headers={**h, "Idempotency-Key": str(uuid4())},
        )

    r = await post("50")
    assert r.status_code == 422 and r.json()["error"]["code"] == "AMOUNT_TOO_LOW"
    r = await post("19000.01")
    assert r.status_code == 402 and r.json()["error"]["code"] == "INSUFFICIENT_BALANCE"
    db_session.add(AppSetting(key="card_monthly_funding_limit", value="1000.00"))
    db_session.commit()
    r = await post("1500")
    assert r.status_code == 422 and r.json()["error"]["code"] == "CARD_MONTHLY_LIMIT"
    assert r.json()["error"]["details"] == {"monthly_funding_left": "1000.00"}
    r = await post("0")
    assert r.status_code == 422  # validation


@pytest.mark.asyncio
async def test_fund_step_up_is_428(client, db_session, _quiet, monkeypatch):
    from app.services import card_funding_service as cfs
    from app.services.transaction_gate import StepUpRequired

    _, h, card_id = await _card(client, db_session)

    class Gate:
        def __init__(self, *a, **k):
            pass

        def enforce(self, **kw):
            raise StepUpRequired({"step_up_id": "opaque", "methods": ["face"]})

    monkeypatch.setattr(cfs, "TransactionGate", Gate)
    r = await client.post(
        f"{URL}/{card_id}/fund",
        json={"amount": "5000"},
        headers={**h, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 428, r.text
    assert r.json()["error"]["code"] == "STEP_UP_REQUIRED"
    assert r.json()["error"]["details"]["step_up_id"] == "opaque"


@pytest.mark.asyncio
async def test_unfund_is_202_and_works_with_the_flag_off(client, db_session, _quiet):
    user, h, card_id = await _card(client, db_session)
    fake = get_fake_anchor()
    anchor_card_id = db_session.get(Card, UUID(card_id)).anchor_card_id
    fake.set_card_balance(anchor_card_id, 300_000)
    db_session.query(AppSetting).filter_by(key="cards_enabled").update({"value": "false"})
    db_session.commit()
    body_h = {k: v for k, v in h.items() if k != "X-Pin-Token"}  # no PIN to move money home
    r = await client.post(
        f"{URL}/{card_id}/unfund",
        json={"amount": "2500"},
        headers={**body_h, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 202, r.text
    t = r.json()["data"]["transfer"]
    assert t["status"] == "completed" and t["direction"] == "unfund"
    db_session.expire_all()
    assert db_session.query(Wallet).filter_by(user_id=user.id).one().balance == Decimal("21500.00")
    # Funding stays off with the flag.
    r = await client.post(
        f"{URL}/{card_id}/fund",
        json={"amount": "1000"},
        headers={**h, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 403 and r.json()["error"]["code"] == "FEATURE_DISABLED"


@pytest.mark.asyncio
async def test_unfund_more_than_the_card_holds(client, db_session, _quiet):
    _, h, card_id = await _card(client, db_session)
    r = await client.post(
        f"{URL}/{card_id}/unfund",
        json={"amount": "100"},
        headers={**h, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 402 and r.json()["error"]["code"] == "INSUFFICIENT_BALANCE"
    assert r.json()["error"]["details"] == {"card_balance": "0.00"}


@pytest.mark.asyncio
async def test_other_users_card_cannot_be_funded(client, db_session, _quiet):
    _, _h1, card_id = await _card(client, db_session)
    _, h2 = await _seed_logged_in_user(client, email="g@g.co", phone="+2348000010003")
    _anchor_user(db_session, "g@g.co", dep="dep-card-api-3")
    pin = await _pin(client, h2)
    r = await client.post(
        f"{URL}/{card_id}/fund",
        json={"amount": "1000"},
        headers={**h2, "X-Pin-Token": pin, "Idempotency-Key": str(uuid4())},
    )
    assert r.status_code == 404 and r.json()["error"]["code"] == "CARD_NOT_FOUND"


# ── card payments (Task C5) ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_payments_list_newest_first_and_paged(client, db_session, _quiet):
    from app.services.card_payment_service import CardPaymentService

    _, h, card_id = await _card(client, db_session)
    fake = get_fake_anchor()
    anchor_card_id = db_session.get(Card, UUID(card_id)).anchor_card_id
    fake.set_card_balance(anchor_card_id, 1_000_000)
    svc = CardPaymentService(db_session, card_client=fake)
    for n in range(3):
        p = fake.add_card_payment(anchor_card_id, 10_000 * (n + 1), status="SETTLED")
        await svc.on_payment_event(p.id, "cardPayment.settled")
    r = await client.get(f"{URL}/{card_id}/payments?limit=2", headers=h)
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert len(d["payments"]) == 2 and d["next_cursor"]
    first = d["payments"][0]
    assert set(first) >= {"id", "status", "amount", "spent", "merchant_name", "transaction_date"}
    assert first["status"] == "settled"
    _no_card_data(r.json())
    r = await client.get(
        f"{URL}/{card_id}/payments", params={"cursor": d["next_cursor"]}, headers=h
    )
    assert len(r.json()["data"]["payments"]) == 1 and r.json()["data"]["next_cursor"] is None
    r = await client.get(f"{URL}/{card_id}/payments?cursor=nope", headers=h)
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_CURSOR"
    # Open while the flag is off, like the card itself.
    db_session.query(AppSetting).filter_by(key="cards_enabled").update({"value": "false"})
    db_session.commit()
    r = await client.get(f"{URL}/{card_id}/payments", headers=h)
    assert r.status_code == 200 and len(r.json()["data"]["payments"]) == 3


@pytest.mark.asyncio
async def test_other_users_card_payments_are_404(client, db_session, _quiet):
    _, _h1, card_id = await _card(client, db_session)
    _, h2 = await _seed_logged_in_user(client, email="g@g.co", phone="+2348000010003")
    r = await client.get(f"{URL}/{card_id}/payments", headers=h2)
    assert r.status_code == 404 and r.json()["error"]["code"] == "CARD_NOT_FOUND"


# ── freeze, unfreeze and close (Task C6) ────────────────────────────────────


@pytest.fixture
def _no_tasks(monkeypatch):
    from app.services import card_terminate_service as cts

    monkeypatch.setattr(cts, "enqueue_step", lambda cid: None)


@pytest.mark.asyncio
async def test_freeze_and_unfreeze_work_with_the_flag_off(client, db_session, _quiet):
    user, h, card_id = await _card(client, db_session)
    db_session.query(AppSetting).filter_by(key="cards_enabled").update({"value": "false"})
    db_session.commit()
    no_pin = {k: v for k, v in h.items() if k != "X-Pin-Token"}
    r = await client.post(f"{URL}/{card_id}/freeze", headers=no_pin)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "frozen" and r.json()["data"]["frozen_by_user"] is True
    _no_card_data(r.json())
    # Unfreezing lets money move again: PIN token required.
    r = await client.post(f"{URL}/{card_id}/unfreeze", headers=no_pin)
    assert r.status_code == 401
    r = await client.post(f"{URL}/{card_id}/unfreeze", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "active"


@pytest.mark.asyncio
async def test_compliance_frozen_card_answers_423_neutral(client, db_session, _quiet, _no_tasks):
    user, h, card_id = await _card(client, db_session)
    db_session.query(Card).filter(Card.id == UUID(card_id)).update(
        {"status": "compliance_frozen", "compliance_frozen_at": Card.created_at}
    )
    db_session.commit()
    for method, path in (
        ("post", f"{URL}/{card_id}/unfreeze"),
        ("post", f"{URL}/{card_id}/freeze"),
        ("delete", f"{URL}/{card_id}"),
    ):
        r = await getattr(client, method)(path, headers=h)
        assert r.status_code == 423, (path, r.text)
        err = r.json()["error"]
        assert err["code"] == "CARD_UNAVAILABLE"
        assert err["message"] == "Your card is not available right now. Please contact support."
    r = await client.get(f"{URL}/{card_id}", headers=h)
    assert r.json()["data"]["status"] == "unavailable"


@pytest.mark.asyncio
async def test_close_is_202_closing_and_needs_pin(client, db_session, _quiet, _no_tasks):
    user, h, card_id = await _card(client, db_session)
    no_pin = {k: v for k, v in h.items() if k != "X-Pin-Token"}
    r = await client.delete(f"{URL}/{card_id}", headers=no_pin)
    assert r.status_code == 401
    r = await client.delete(f"{URL}/{card_id}", headers=h)
    assert r.status_code == 202, r.text
    assert r.json()["data"]["status"] == "closing"
    r = await client.delete(f"{URL}/{card_id}", headers=h)  # idempotent while closing
    assert r.status_code == 202 and r.json()["data"]["status"] == "closing"
    r = await client.post(f"{URL}/{card_id}/freeze", headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "CARD_NOT_ACTIVE"


@pytest.mark.asyncio
async def test_other_users_card_cannot_be_frozen_or_closed(client, db_session, _quiet):
    _, _, card_id = await _card(client, db_session)
    _, other = await _seed_logged_in_user(client, email="of@f.co", phone="+2348000010007")
    r = await client.post(f"{URL}/{card_id}/freeze", headers=other)
    assert r.status_code == 404
    pin = await _pin(client, other)
    r = await client.delete(f"{URL}/{card_id}", headers={**other, "X-Pin-Token": pin})
    assert r.status_code == 404


# ── showing the card details (Task C7) ──────────────────────────────────────


@pytest.mark.asyncio
async def test_reveal_answers_a_pass_not_card_data(client, db_session, _quiet):
    user, h, card_id = await _card(client, db_session)
    h = {**h, "X-Pin-Token": await _pin(client, h)}
    r = await client.post(f"{URL}/{card_id}/reveal", headers=h)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    data = r.json()["data"]
    assert set(data) == {"reveal_token", "expires_at", "expires_in_seconds", "details_url"}
    # The fake card client points the app at our own fake details route.
    assert data["expires_in_seconds"] == 300
    assert data["details_url"].endswith("/api/v1/cards/fake-details")
    # The pass is the only allowed secret here; still no card data.
    _no_card_data({k: v for k, v in data.items() if k != "reveal_token"})
    # The same PIN token opens the details once.
    r = await client.post(f"{URL}/{card_id}/reveal", headers=h)
    assert r.status_code == 401 and r.json()["error"]["code"] == "PIN_TOKEN_STALE"
    assert r.json()["error"]["message"] == "Enter your PIN again to see your card details."


@pytest.mark.asyncio
async def test_reveal_needs_pin_flag_and_own_card(client, db_session, _quiet):
    user, h, card_id = await _card(client, db_session)
    no_pin = {k: v for k, v in h.items() if k != "X-Pin-Token"}
    r = await client.post(f"{URL}/{card_id}/reveal", headers=no_pin)
    assert r.status_code == 401 and r.json()["error"]["code"] == "PIN_TOKEN_REQUIRED"
    _, h2 = await _seed_logged_in_user(client, email="rv@r.co", phone="+2348000010009")
    r = await client.post(
        f"{URL}/{card_id}/reveal", headers={**h2, "X-Pin-Token": await _pin(client, h2)}
    )
    assert r.status_code == 404
    db_session.query(AppSetting).filter_by(key="cards_enabled").update({"value": "false"})
    db_session.commit()
    r = await client.post(
        f"{URL}/{card_id}/reveal", headers={**h, "X-Pin-Token": await _pin(client, h)}
    )
    assert r.status_code == 403 and r.json()["error"]["code"] == "FEATURE_DISABLED"


# ── Fake card details route (staging fake card client only) ────────────────

FAKE_DETAILS = f"{URL}/fake-details"


async def _reveal(client, db_session):
    user, h, card_id = await _card(client, db_session)
    h = {**h, "X-Pin-Token": await _pin(client, h)}
    r = await client.post(f"{URL}/{card_id}/reveal", headers=h)
    assert r.status_code == 200, r.text
    return card_id, r.json()["data"]


@pytest.mark.asyncio
async def test_fake_details_answers_what_the_app_reads(client, db_session, _quiet, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_CARDS_FAKE", True)
    card_id, grant = await _reveal(client, db_session)
    path = grant["details_url"].split("://", 1)[1].split("/", 1)[1]
    assert f"/{path}" == FAKE_DETAILS
    r = await client.get(FAKE_DETAILS, headers={"Authorization": f"Bearer {grant['reveal_token']}"})
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    data = r.json()["data"]
    card = db_session.get(Card, UUID(card_id))
    assert data["type"] == "CardDetails" and data["id"] == card.anchor_card_id
    attrs = data["attributes"]
    assert set(attrs) == {"pan", "cvv", "expiryMonth", "expiryYear"}
    assert attrs["pan"].endswith(card.last4) and len(attrs["pan"]) == 16


@pytest.mark.asyncio
async def test_fake_details_refuses_a_bad_or_missing_token(client, db_session, _quiet, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_CARDS_FAKE", True)
    await _reveal(client, db_session)
    for headers in ({}, {"Authorization": "Bearer not-a-real-token"}, {"Authorization": "x"}):
        r = await client.get(FAKE_DETAILS, headers=headers)
        assert r.status_code == 401, headers
        assert r.json()["error"]["code"] == "CARD_DETAILS_TOKEN_INVALID"


@pytest.mark.asyncio
async def test_fake_details_is_404_with_the_flag_off(client, db_session, _quiet, monkeypatch):
    _, grant = await _reveal(client, db_session)
    monkeypatch.setattr(settings, "ANCHOR_CARDS_FAKE", False)
    r = await client.get(FAKE_DETAILS, headers={"Authorization": f"Bearer {grant['reveal_token']}"})
    assert r.status_code == 404
    assert "data" not in r.json() or r.json()["data"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("env", ["production", "prod", "live"])
async def test_fake_details_refuses_outside_dev_test_staging(
    client, db_session, _quiet, monkeypatch, env
):
    monkeypatch.setattr(settings, "ANCHOR_CARDS_FAKE", True)
    _, grant = await _reveal(client, db_session)
    monkeypatch.setattr(settings, "ENVIRONMENT", env)
    r = await client.get(FAKE_DETAILS, headers={"Authorization": f"Bearer {grant['reveal_token']}"})
    assert r.status_code == 404


@pytest.mark.parametrize("env", ["production", "prod", "live", "Production "])
def test_fake_details_route_not_registered_in_production(env):
    from fastapi import APIRouter

    from app.api.v1.endpoints.fake_card_details import include_fake_card_details

    api = APIRouter()
    assert include_fake_card_details(api, env) is False
    assert not any("fake-details" in getattr(r, "path", "") for r in api.routes)
    staging = APIRouter()
    assert include_fake_card_details(staging, "staging") is True
    assert any(getattr(r, "path", "") == "/cards/fake-details" for r in staging.routes)


def test_fake_details_route_comes_before_the_card_id_route():
    paths = [getattr(r, "path", "") for r in app.routes]
    assert paths.index(FAKE_DETAILS) < paths.index(f"{URL}/{{card_id}}")


# ── "Report a problem" with a payment (Task C8) ─────────────────────────────


def _card_payment(db, card_id) -> str:
    from app.db.models.card import CardPayment

    card = db.get(Card, UUID(str(card_id)))
    p = CardPayment(
        card_id=card.id, user_id=card.user_id, anchor_payment_id=f"pay-{uuid4().hex[:8]}",
        status="SETTLED", currency="NGN", amount_authorized=Decimal("2500.00"),
        amount_settled=Decimal("2500.00"), merchant_name="Shop",
    )
    db.add(p)
    db.commit()
    return str(p.id)


@pytest.mark.asyncio
async def test_report_not_recognised_is_201_and_freezes(client, db_session, _quiet):
    _, h, card_id = await _card(client, db_session)
    pay = _card_payment(db_session, card_id)
    url = f"{URL}/{card_id}/payments/{pay}/report"
    r = await client.post(url, json={"reason": "not_recognised", "note": "Not me"}, headers=h)
    assert r.status_code == 201, r.text
    data = r.json()["data"]
    assert set(data) == {"report", "card", "message"}
    assert data["report"]["status"] == "open" and data["report"]["reason"] == "not_recognised"
    assert data["card"]["status"] == "frozen" and data["card"]["frozen_by_user"] is True
    assert data["message"] == "Thanks. Our team will look into this and get back to you."
    r = await client.post(url, json={"reason": "other"}, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "CARD_REPORT_EXISTS"
    r = await client.post(url, json={"reason": "stolen"}, headers=h)
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_report_other_users_card_or_unknown_payment(client, db_session, _quiet):
    _, h, card_id = await _card(client, db_session)
    pay = _card_payment(db_session, card_id)
    r = await client.post(f"{URL}/{card_id}/payments/{uuid4()}/report",
                          json={"reason": "other"}, headers=h)
    assert r.status_code == 404 and r.json()["error"]["code"] == "CARD_PAYMENT_NOT_FOUND"
    _, other = await _seed_logged_in_user(client, email="or@f.co", phone="+2348000010008")
    r = await client.post(f"{URL}/{card_id}/payments/{pay}/report",
                          json={"reason": "other"}, headers=other)
    assert r.status_code == 404 and r.json()["error"]["code"] == "CARD_NOT_FOUND"
