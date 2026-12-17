"""POST /transfers/p2p: idempotency, PIN token, narration, error mapping."""

import re
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

import tests.e2e.test_auth_full_flows as _e2e_mod
from app.api.deps import get_db, get_email_provider, get_redis, get_token_store
from app.core.config import settings
from app.core.limiter import limiter
from app.db.models._enums import TransactionStatus, TransactionType, WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.app_setting import AppSetting
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.integrations.anchor.factory import get_fake_anchor, reset_fake_anchor
from app.integrations.email.fake import FakeEmailClient
from app.main import app
from app.services.p2p_errors import (
    ACCOUNT_FROZEN_MESSAGE,
    INSUFFICIENT_BALANCE_MESSAGE,
    PAYMENT_DECLINED_MESSAGE,
    p2p_money_http_error,
)
from app.services.p2p_recipient_service import P2PRecipientService
from app.services.token_store import RedisTokenStore
from tests.e2e.test_auth_full_flows import _seed_logged_in_user
from tests.services.test_p2p_recipient_service import make_user

URL = "/api/v1/transfers/p2p"
SENDER_DEP = "dep-p2p-sender"
RCPT_DEP = "dep-p2p-rcpt"
MASTER = "master-p2p-1"
SENDER_ACCT = "5500000099"
_email_client = FakeEmailClient()


@pytest_asyncio.fixture
async def client(db_session, monkeypatch):
    def _get_db():
        yield db_session

    fake_redis = FakeRedis(decode_responses=True)

    async def _get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = lambda: RedisTokenStore(redis=fake_redis)
    app.dependency_overrides[get_email_provider] = lambda: _email_client
    app.dependency_overrides[get_redis] = _get_redis
    reset_fake_anchor()
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)
    _email_client.sent.clear()
    orig = _e2e_mod._e2e_email_client
    _e2e_mod._e2e_email_client = _email_client
    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        c.fake_redis = fake_redis
        yield c
    limiter.enabled = True
    _e2e_mod._e2e_email_client = orig
    await fake_redis.aclose()
    app.dependency_overrides.clear()


async def _pin_token(client, headers) -> str:
    r = await client.post("/api/v1/auth/pin/verify", json={"pin": "8527"}, headers=headers)
    return r.json()["data"]["pin_token"]


def _sender(db, *, balance="100000.00", kyc=KycLevel.tier_2, anchor=True) -> User:
    user = db.query(User).filter(User.email == "e@e.co").one()
    user.kyc_level = kyc
    wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
    if wallet is None:
        wallet = Wallet(user_id=user.id)
        db.add(wallet)
    wallet.balance = Decimal(balance)
    wallet.balance_cap = Decimal("300000.00")
    wallet.provider = WalletProvider.anchor if anchor else WalletProvider.paystack
    if anchor:
        db.add(
            AnchorAccount(
                user_id=user.id,
                status=AnchorAccountStatus.active,
                deposit_account_id=SENDER_DEP,
                account_number=SENDER_ACCT,
            )
        )
    db.commit()
    fake = get_fake_anchor()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(SENDER_DEP, 100_000_000)
    fake.set_balance(MASTER, 100_000_000)
    return user


def _recipient(db, dep=RCPT_DEP, **kw) -> User:
    r = make_user(db, first="Ada", middle="Chinwe", last="Obi", **kw)
    r.anchor_account.deposit_account_id = dep
    db.commit()
    get_fake_anchor().set_balance(dep, 0)
    return r


def _ref(db, client, sender, recipient) -> str:
    return P2PRecipientService(db, client.fake_redis).issue_ref(sender.id, recipient.id)


def _hdrs(headers, pin, key=None) -> dict:
    return {**headers, "X-Pin-Token": pin, "Idempotency-Key": key or str(uuid4())}


async def _setup(client, db, **sender_kw):
    _, headers = await _seed_logged_in_user(client)
    sender = _sender(db, **sender_kw)
    rcpt = _recipient(db)
    pin = await _pin_token(client, headers)
    return sender, rcpt, headers, pin


def _make_next_send_unknown(monkeypatch) -> None:
    """The create lands at Anchor, then the caller sees a 503 and the follow-up
    lookup is unavailable too: the outcome is unknown (pending)."""
    from app.integrations.anchor.errors import AnchorUnavailable

    fake = get_fake_anchor()
    orig = fake.get_transfer_by_reference
    calls = {"n": 0}

    async def flaky(reference):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise AnchorUnavailable(503, "x")
        return await orig(reference)

    monkeypatch.setattr(fake, "get_transfer_by_reference", flaky)
    fake.fail_next(503, after_record=True)


def _body(ref, amount="1000.00", **extra) -> dict:
    return {"recipient_ref": ref, "amount": amount, **extra}


def _err(r) -> dict:
    return r.json()["error"]


@pytest.mark.asyncio
async def test_send_success_200_shape(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    r = await client.post(
        URL, json=_body(_ref(db_session, client, sender, rcpt)), headers=_hdrs(headers, pin)
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert set(data) == {
        "reference",
        "status",
        "amount",
        "recipient_name",
        "narration",
        "created_at",
    }
    assert data["status"] == "success"
    assert data["amount"] == "1000.00"
    assert data["recipient_name"] == "Ada Chinwe Obi"
    assert data["narration"] is None
    assert get_fake_anchor()._balances[RCPT_DEP] == 100_000


@pytest.mark.asyncio
async def test_send_requires_idempotency_key_and_pin_token(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    body = _body(_ref(db_session, client, sender, rcpt))
    r = await client.post(URL, json=body, headers={**headers, "X-Pin-Token": pin})
    assert r.status_code == 400
    assert _err(r)["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    r = await client.post(URL, json=body, headers={**headers, "Idempotency-Key": str(uuid4())})
    assert r.status_code == 401
    assert _err(r)["code"] == "PIN_TOKEN_REQUIRED"


@pytest.mark.asyncio
async def test_replay_same_key_returns_same_and_moves_once(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    body = _body(_ref(db_session, client, sender, rcpt))
    h = _hdrs(headers, pin)
    r1 = await client.post(URL, json=body, headers=h)
    r2 = await client.post(URL, json=body, headers=h)
    assert r1.status_code == r2.status_code == 200
    assert r1.json() == r2.json()
    assert get_fake_anchor()._balances[RCPT_DEP] == 100_000
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).count() == 1


@pytest.mark.asyncio
async def test_same_key_different_body_409_conflict(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    h = _hdrs(headers, pin)
    assert (await client.post(URL, json=_body(ref), headers=h)).status_code == 200
    r = await client.post(URL, json=_body(ref, "2000.00"), headers=h)
    assert r.status_code == 409
    assert _err(r)["code"] == "IDEMPOTENCY_CONFLICT"


@pytest.mark.asyncio
async def test_same_key_different_narration_409_conflict(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    h = _hdrs(headers, pin)
    assert (await client.post(URL, json=_body(ref, narration="rent"), headers=h)).status_code == 200
    r = await client.post(URL, json=_body(ref, narration="food"), headers=h)
    assert r.status_code == 409
    assert _err(r)["code"] == "IDEMPOTENCY_CONFLICT"
    # the same note after cleaning is the same request
    r = await client.post(URL, json=_body(ref, narration="  rent \n"), headers=h)
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_narration_too_long_422_exact_copy(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    r = await client.post(URL, json=_body(ref, narration="x" * 101), headers=_hdrs(headers, pin))
    assert r.status_code == 422
    assert _err(r)["code"] == "NARRATION_TOO_LONG"
    assert _err(r)["message"] == "Keep your note to 100 characters or fewer."
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [101, 1001, 5000])
async def test_narration_over_100_any_raw_length_is_coded_and_not_echoed(
    client, db_session, length
):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    text = "zq" * (length // 2) + "z" * (length % 2)
    r = await client.post(URL, json=_body(ref, narration=text), headers=_hdrs(headers, pin))
    assert r.status_code == 422
    assert _err(r)["code"] == "NARRATION_TOO_LONG"
    assert _err(r)["message"] == "Keep your note to 100 characters or fewer."
    assert "zqzq" not in r.text
    assert len(get_fake_anchor()._transfers) == 0


@pytest.mark.asyncio
async def test_huge_raw_narration_rejected_before_cleaning(client, db_session, monkeypatch):
    from app.api.v1.endpoints import transfers

    def boom(_text):
        raise AssertionError("clean_narration must not run on an oversized raw note")

    monkeypatch.setattr(transfers, "clean_narration", boom)
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    r = await client.post(
        URL, json=_body(ref, narration="zq" * 50_000), headers=_hdrs(headers, pin)
    )
    assert r.status_code == 422
    assert _err(r)["code"] == "NARRATION_TOO_LONG"
    assert _err(r)["message"] == "Keep your note to 100 characters or fewer."
    assert "zqzq" not in r.text


@pytest.mark.asyncio
async def test_validation_errors_never_echo_pii_fields(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    r = await client.post(
        URL,
        json={"recipient_ref": "refsecret" * 400, "amount": "abc", "narration": 12345},
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 422
    assert "refsecret" not in r.text
    assert "12345" not in r.text


def test_scrub_pii_inputs_drops_input_for_named_fields():
    from app.middleware.error_handler import _scrub_pii_inputs

    errs = [
        {"loc": ("body", f), "input": "secret", "msg": "m", "type": "t"}
        for f in ("narration", "note", "value", "recipient_ref")
    ] + [{"loc": ("body", "amount"), "input": "abc", "msg": "m", "type": "t"}]
    out = _scrub_pii_inputs(errs)
    assert all("input" not in e for e in out[:4])
    assert out[4]["input"] == "abc"


@pytest.mark.asyncio
async def test_narration_returned_and_stored(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    r = await client.post(
        URL, json=_body(ref, narration="  Rent \n for  May "), headers=_hdrs(headers, pin)
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["narration"] == "Rent for May"
    tx = db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).one()
    assert tx.meta["narration"] == "Rent for May"


@pytest.mark.asyncio
async def test_expired_recipient_ref_400(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _sender(db_session)
    pin = await _pin_token(client, headers)
    r = await client.post(URL, json=_body("garbage.token"), headers=_hdrs(headers, pin))
    assert r.status_code == 400
    assert _err(r)["code"] == "RECIPIENT_EXPIRED"
    assert _err(r)["message"] == "Search for the person again."


@pytest.mark.asyncio
async def test_ref_from_other_sender_400(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    other = make_user(db_session)
    ref = _ref(db_session, client, other, rcpt)
    r = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    assert r.status_code == 400
    assert _err(r)["code"] == "RECIPIENT_EXPIRED"


@pytest.mark.asyncio
async def test_self_422(client, db_session):
    sender, _rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, sender)
    r = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    assert r.status_code == 422
    assert _err(r)["code"] == "CANNOT_SEND_TO_SELF"
    assert _err(r)["message"] == "You cannot send money to yourself."
    assert len(get_fake_anchor()._transfers) == 0


@pytest.mark.asyncio
async def test_paystack_sender_in_public_mode_403_bvn_required(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session, anchor=False)
    ref = _ref(db_session, client, sender, rcpt)
    r = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    assert r.status_code == 403
    assert _err(r)["code"] == "BVN_REQUIRED"
    assert _err(r)["message"] == "Verify your BVN to use your balance. Your money is safe."
    assert len(get_fake_anchor()._transfers) == 0


@pytest.mark.asyncio
async def test_locally_frozen_sender_403_no_anchor_call(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    acct = db_session.query(AnchorAccount).filter_by(user_id=sender.id).one()
    acct.status = AnchorAccountStatus.frozen
    db_session.commit()
    r = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    assert r.status_code == 403
    assert _err(r)["code"] == "ACCOUNT_FROZEN"
    assert len(get_fake_anchor()._transfers) == 0


@pytest.mark.asyncio
async def test_unreachable_recipient_404_neutral(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    rcpt.is_active = False
    db_session.commit()
    r = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    assert r.status_code == 404
    assert _err(r)["code"] == "RECIPIENT_NOT_FOUND"


@pytest.mark.asyncio
async def test_limit_errors_exact_copy_and_details(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session, balance="300000.00")
    ref = _ref(db_session, client, sender, rcpt)
    r = await client.post(URL, json=_body(ref, "100000.01"), headers=_hdrs(headers, pin))
    assert r.status_code == 422
    err = _err(r)
    assert err["code"] == "TRANSFER_LIMIT_EXCEEDED"
    assert err["message"] == "The most you can send at once is ₦100,000."
    assert err["details"]["limit"] == "per_transaction"
    # fill the day: two sends of 100,000, then 50,000 more fits, 50,001 does not
    for _ in range(2):
        ok = await client.post(URL, json=_body(ref, "100000.00"), headers=_hdrs(headers, pin))
        assert ok.status_code == 200, ok.text
    r = await client.post(URL, json=_body(ref, "100.00"), headers=_hdrs(headers, pin))
    assert r.status_code == 422
    assert _err(r)["message"] == "You have reached your daily sending limit."
    assert _err(r)["details"] == {"limit": "daily", "remaining": "0.00"}


@pytest.mark.asyncio
async def test_daily_limit_remaining_copy(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session, balance="300000.00")
    ref = _ref(db_session, client, sender, rcpt)
    for amt in ("100000.00", "90000.00"):
        ok = await client.post(URL, json=_body(ref, amt), headers=_hdrs(headers, pin))
        assert ok.status_code == 200, ok.text
    r = await client.post(URL, json=_body(ref, "20000.00"), headers=_hdrs(headers, pin))
    assert r.status_code == 422
    assert _err(r)["message"] == "You can send ₦10,000 more today."
    assert _err(r)["details"] == {"limit": "daily", "remaining": "10000.00"}


@pytest.mark.asyncio
async def test_amount_too_low_422(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    r = await client.post(URL, json=_body(ref, "99.99"), headers=_hdrs(headers, pin))
    assert r.status_code == 422
    assert _err(r)["code"] == "AMOUNT_TOO_LOW"
    assert _err(r)["message"] == "The least you can send is ₦100."


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", ["0", "-5.00", "10.001", "abc", 100.5])
async def test_bad_amounts_rejected_by_schema(client, db_session, amount):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    r = await client.post(URL, json=_body(ref, amount), headers=_hdrs(headers, pin))
    assert r.status_code == 422
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).count() == 0


@pytest.mark.asyncio
async def test_insufficient_402(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session, balance="500.00")
    ref = _ref(db_session, client, sender, rcpt)
    r = await client.post(URL, json=_body(ref, "1000.00"), headers=_hdrs(headers, pin))
    assert r.status_code == 402
    assert _err(r)["code"] == "INSUFFICIENT_BALANCE"
    assert get_fake_anchor()._balances[RCPT_DEP] == 0


@pytest.mark.asyncio
async def test_frozen_403(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    get_fake_anchor().freeze(SENDER_DEP)
    r = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    assert r.status_code == 403
    assert _err(r)["code"] == "ACCOUNT_FROZEN"
    assert _err(r)["message"] == "Your account is on hold. Please contact support."


@pytest.mark.asyncio
async def test_frozen_destination_422_neutral(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    get_fake_anchor().freeze_destination(RCPT_DEP)
    r = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    assert r.status_code == 422
    assert _err(r)["code"] == "RECIPIENT_UNAVAILABLE"
    assert (
        _err(r)["message"] == "We could not send to this account right now. Please try again later."
    )


@pytest.mark.asyncio
async def test_failed_send_releases_key_for_retry(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    h = _hdrs(headers, pin)
    get_fake_anchor().freeze(SENDER_DEP)
    assert (await client.post(URL, json=_body(ref), headers=h)).status_code == 403
    get_fake_anchor().unfreeze(SENDER_DEP)
    r = await client.post(URL, json=_body(ref), headers=h)
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_unknown_returns_pending_200_and_replay_reads_current_status(
    client, db_session, monkeypatch
):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    h = _hdrs(headers, pin)
    _make_next_send_unknown(monkeypatch)
    r = await client.post(URL, json=_body(ref), headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "pending"
    again = await client.post(URL, json=_body(ref), headers=h)
    assert again.json()["data"]["status"] == "pending"
    tx = db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).one()
    tx.status = TransactionStatus.success
    db_session.commit()
    final = await client.post(URL, json=_body(ref), headers=h)
    assert final.status_code == 200
    assert final.json()["data"]["status"] == "success"
    assert final.json()["data"]["reference"] == r.json()["data"]["reference"]


@pytest.mark.asyncio
async def test_new_send_while_one_unresolved_409_in_flight(client, db_session, monkeypatch):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    _make_next_send_unknown(monkeypatch)
    first = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    assert first.json()["data"]["status"] == "pending"
    r = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    assert r.status_code == 409
    assert _err(r)["code"] == "TX_IN_FLIGHT"


@pytest.mark.asyncio
async def test_kill_switch_503(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    db_session.add(AppSetting(key="anchor_p2p_enabled", value="false"))
    db_session.commit()
    r = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    assert r.status_code == 503
    assert _err(r)["code"] == "PAYMENTS_UNAVAILABLE"
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).count() == 0


@pytest.mark.asyncio
async def test_response_identical_for_recipient_over_cap(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    other = _recipient(db_session, dep="dep-p2p-rcpt-2")
    wallet = db_session.query(Wallet).filter(Wallet.user_id == other.id).one()
    wallet.balance = Decimal("299999.00")
    wallet.balance_cap = Decimal("300000.00")
    db_session.commit()
    normal = await client.post(
        URL, json=_body(_ref(db_session, client, sender, rcpt)), headers=_hdrs(headers, pin)
    )
    over = await client.post(
        URL, json=_body(_ref(db_session, client, sender, other)), headers=_hdrs(headers, pin)
    )
    assert normal.status_code == over.status_code == 200, over.text

    def shape(r):
        d = dict(r.json()["data"])
        d.pop("reference"), d.pop("created_at")
        return d

    assert shape(normal) == shape(over)
    # the cap crossing is real (recipient is spend locked) but invisible to the sender
    db_session.expire_all()
    locked = db_session.query(Wallet).filter(Wallet.user_id == other.id).one()
    assert locked.spend_locked is True
    assert "lock" not in over.text.lower() and "cap" not in over.text.lower()


@pytest.mark.asyncio
async def test_error_bodies_never_contain_phone_account_or_narration(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session, balance="500.00")
    note = "secretnote123"
    ref = _ref(db_session, client, sender, rcpt)
    bodies = []
    bodies.append(
        await client.post(
            URL, json=_body(ref, "1000.00", narration=note), headers=_hdrs(headers, pin)
        )
    )  # 402
    bodies.append(
        await client.post(
            URL, json=_body(ref, "10.00", narration=note), headers=_hdrs(headers, pin)
        )
    )  # 422 low
    bodies.append(
        await client.post(
            URL, json=_body(ref, "200000.00", narration=note), headers=_hdrs(headers, pin)
        )
    )
    bodies.append(
        await client.post(URL, json=_body("bad.ref", narration=note), headers=_hdrs(headers, pin))
    )
    bodies.append(
        await client.post(URL, json=_body(ref, narration=note * 20), headers=_hdrs(headers, pin))
    )
    assert all(b.status_code >= 400 for b in bodies)
    for b in bodies:
        for secret in (
            rcpt.phone,
            rcpt.phone[-10:],
            rcpt.anchor_account.account_number,
            SENDER_ACCT,
            note,
            str(rcpt.id),
        ):
            assert secret not in b.text


def test_no_dashes_in_new_copy():
    from app.services import p2p_errors

    for name in dir(p2p_errors):
        if name.endswith("_MESSAGE"):
            text = getattr(p2p_errors, name)
            assert "—" not in text and "–" not in text, name
    # limit copy built at runtime
    from app.services.anchor_money_errors import LimitExceeded

    for exc in (
        LimitExceeded("per_transaction", limit=Decimal("100000")),
        LimitExceeded("daily", limit=Decimal("200000"), remaining=Decimal("12.50")),
    ):
        msg = p2p_money_http_error(exc).detail["message"]
        assert "—" not in msg and "–" not in msg
        assert not re.search(r"\s-\s", msg)


def test_reused_copy_matches_phase4():
    from app.api.v1.endpoints import bills

    assert ACCOUNT_FROZEN_MESSAGE == bills.ACCOUNT_FROZEN_MESSAGE
    assert PAYMENT_DECLINED_MESSAGE == bills.PAYMENT_DECLINED_MESSAGE
    assert INSUFFICIENT_BALANCE_MESSAGE == "Wallet balance is not enough for this purchase"


@pytest.mark.asyncio
async def test_send_while_migration_credit_outstanding_409_balance_moving(client, db_session):
    from app.db.models._enums import SpendLockReason
    from app.services.anchor_money_errors import BALANCE_MOVING_MESSAGE

    sender, rcpt, headers, pin = await _setup(client, db_session)
    w = db_session.query(Wallet).filter(Wallet.user_id == sender.id).one()
    w.spend_locked = True
    w.spend_locked_reason = SpendLockReason.migrating
    db_session.commit()
    r = await client.post(
        URL, json=_body(_ref(db_session, client, sender, rcpt)), headers=_hdrs(headers, pin)
    )
    assert r.status_code == 409, r.text
    assert _err(r)["code"] == "BALANCE_MOVING" and _err(r)["message"] == BALANCE_MOVING_MESSAGE
    assert get_fake_anchor()._balances[RCPT_DEP] == 0


@pytest.mark.asyncio
async def test_send_over_cap_lock_keeps_423(client, db_session):
    from app.db.models._enums import SpendLockReason

    sender, rcpt, headers, pin = await _setup(client, db_session)
    w = db_session.query(Wallet).filter(Wallet.user_id == sender.id).one()
    w.spend_locked = True
    w.spend_locked_reason = SpendLockReason.over_cap
    db_session.commit()
    r = await client.post(
        URL, json=_body(_ref(db_session, client, sender, rcpt)), headers=_hdrs(headers, pin)
    )
    assert r.status_code == 423 and _err(r)["code"] == "WALLET_SPEND_LOCKED"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["restricted", "suspended"])
async def test_restricted_user_cannot_send_p2p(client, db_session, state):
    """AML Task 5a: an admin-limited sender is refused before any money moves,
    with the neutral 423 ACCOUNT_RESTRICTED (suspended: the token is refused first)."""
    from app.db.models._enums import UserAccessState

    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    sender.access_state = UserAccessState(state)
    db_session.commit()
    r = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    if state == "restricted":
        assert r.status_code == 423 and _err(r)["code"] == "ACCOUNT_RESTRICTED", r.text
    else:
        assert r.status_code == 403 and _err(r)["code"] == "ACCOUNT_SUSPENDED", r.text
    assert get_fake_anchor()._balances[RCPT_DEP] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["suspended", "closed"])
async def test_suspended_recipient_is_not_reachable(client, db_session, state):
    from app.db.models._enums import UserAccessState

    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    rcpt.access_state = UserAccessState(state)
    db_session.commit()
    r = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    assert r.status_code in (404, 422), r.text
    assert get_fake_anchor()._balances[RCPT_DEP] == 0


@pytest.mark.asyncio
async def test_restricted_recipient_still_receives(client, db_session):
    """Restricted users keep money in (plan 4.1)."""
    from app.db.models._enums import UserAccessState

    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = _ref(db_session, client, sender, rcpt)
    rcpt.access_state = UserAccessState.restricted
    db_session.commit()
    r = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
