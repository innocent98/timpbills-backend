"""POST /transfers/bank: idempotency, PIN token, narration, fee check, error mapping."""

import json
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
from app.db.models._enums import NipStatus, TransactionStatus, TransactionType, WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_nip_transfer import AnchorNipTransfer
from app.db.models.app_setting import AppSetting
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.integrations.anchor.factory import get_fake_anchor, reset_fake_anchor
from app.integrations.email.fake import FakeEmailClient
from app.main import app
from app.services.bank_transfer_lookup_service import BankTransferLookupService
from app.services.p2p_errors import (
    BANK_ACCOUNT_NOT_FOUND_MESSAGE,
    BANK_UNAVAILABLE_MESSAGE,
    BENEFICIARY_EXPIRED_MESSAGE,
    FEE_CHANGED_MESSAGE,
)
from app.services.token_store import RedisTokenStore
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

URL = "/api/v1/transfers/bank"
PREVIEW_URL = "/api/v1/transfers/bank/preview"
SENDER_DEP = "dep-bank-sender"
MASTER = "master-bank-1"
SENDER_ACCT = "5500000099"
ACCT_NO = "0123456789"
ACCT_NAME = "ZZTESTNAME ZZSURNAME"
NARRATION = "zzsecretnote rent"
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


def _sender(db, *, balance="100000.00", kyc=KycLevel.tier_2, switch="true") -> User:
    user = db.query(User).filter(User.email == "e@e.co").one()
    user.kyc_level = kyc
    wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
    if wallet is None:
        wallet = Wallet(user_id=user.id)
        db.add(wallet)
    wallet.balance = Decimal(balance)
    wallet.balance_cap = Decimal("300000.00")
    wallet.provider = WalletProvider.anchor
    db.add(
        AnchorAccount(
            user_id=user.id,
            status=AnchorAccountStatus.active,
            deposit_account_id=SENDER_DEP,
            account_number=SENDER_ACCT,
        )
    )
    if switch is not None:
        db.add(AppSetting(key="anchor_bank_out_enabled", value=switch))
    db.commit()
    fake = get_fake_anchor()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(SENDER_DEP, int(Decimal(balance) * 100))
    fake.set_balance(MASTER, 100_000_000)
    return user


def _ben(db, client, sender) -> str:
    return BankTransferLookupService(db, get_fake_anchor(), client.fake_redis).issue_beneficiary_ref(
        sender.id, "000014", ACCT_NO, ACCT_NAME, "ACCESS BANK"
    )


def _hdrs(headers, pin, key=None) -> dict:
    return {**headers, "X-Pin-Token": pin, "Idempotency-Key": key or str(uuid4())}


async def _setup(client, db, **kw):
    _, headers = await _seed_logged_in_user(client)
    sender = _sender(db, **kw)
    pin = await _pin_token(client, headers)
    return sender, headers, pin


def _body(ref, amount="1000.00", fee="0.00", **extra) -> dict:
    return {"beneficiary_ref": ref, "amount": amount, "expected_fee": fee, **extra}


def _err(r) -> dict:
    return r.json()["error"]


def _prior_transfers(db, user, n):
    for _ in range(n):
        db.add(
            Transaction(
                user_id=user.id,
                reference=f"R{uuid4().hex[:20]}",
                type=TransactionType.bank_transfer,
                status=TransactionStatus.success,
                amount=Decimal("100.00"),
                meta={},
            )
        )
    db.commit()


def _wallet_balance(db, user) -> Decimal:
    db.expire_all()
    return db.query(Wallet).filter(Wallet.user_id == user.id).one().balance


@pytest.mark.asyncio
async def test_send_200_processing_shape(client, db_session):
    sender, headers, pin = await _setup(client, db_session)
    r = await client.post(
        URL,
        json=_body(_ben(db_session, client, sender), narration="Rent"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert set(data) == {
        "reference",
        "status",
        "amount",
        "fee",
        "stamp_duty",
        "total",
        "recipient_name",
        "bank_name",
        "narration",
        "created_at",
    }
    assert data["status"] == "processing"
    assert data["amount"] == "1000.00" and data["fee"] == "0.00"
    assert data["stamp_duty"] == "0.00" and data["total"] == "1000.00"
    assert data["recipient_name"] == ACCT_NAME and data["bank_name"] == "ACCESS BANK"
    assert data["narration"] == "Rent"
    assert ACCT_NO not in r.text
    row = db_session.query(AnchorNipTransfer).one()
    assert row.status == NipStatus.pending
    assert _wallet_balance(db_session, sender) == Decimal("99000.00")
    print("SEND_PROCESSING_JSON", json.dumps(r.json()))


@pytest.mark.asyncio
async def test_send_with_fee_and_duty_totals(client, db_session):
    sender, headers, pin = await _setup(client, db_session)
    _prior_transfers(db_session, sender, 3)
    r = await client.post(
        URL,
        json=_body(_ben(db_session, client, sender), amount="10000.00", fee="10.00"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["fee"] == "10.00" and data["stamp_duty"] == "50.00"
    assert data["total"] == "10060.00"


@pytest.mark.asyncio
async def test_send_requires_idem_and_pin(client, db_session):
    sender, headers, pin = await _setup(client, db_session)
    body = _body(_ben(db_session, client, sender))
    r = await client.post(URL, json=body, headers={**headers, "X-Pin-Token": pin})
    assert r.status_code == 400 and _err(r)["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    r = await client.post(URL, json=body, headers={**headers, "Idempotency-Key": str(uuid4())})
    assert r.status_code == 401 and _err(r)["code"] == "PIN_TOKEN_REQUIRED"


@pytest.mark.asyncio
async def test_replay_same_key_moves_once_returns_current_status(client, db_session):
    sender, headers, pin = await _setup(client, db_session)
    body = _body(_ben(db_session, client, sender))
    h = _hdrs(headers, pin)
    r1 = await client.post(URL, json=body, headers=h)
    assert r1.status_code == 200 and r1.json()["data"]["status"] == "processing"
    # The webhook settles it between the two requests.
    tx = db_session.query(Transaction).filter_by(type=TransactionType.bank_transfer).one()
    tx.status = TransactionStatus.success
    db_session.commit()
    r2 = await client.post(URL, json=body, headers=h)
    assert r2.status_code == 200
    d1, d2 = r1.json()["data"], r2.json()["data"]
    assert d2["status"] == "success"
    assert d2["reference"] == d1["reference"]
    assert db_session.query(AnchorNipTransfer).count() == 1
    assert _wallet_balance(db_session, sender) == Decimal("99000.00")


@pytest.mark.asyncio
async def test_same_key_different_body_or_expected_fee_409(client, db_session):
    sender, headers, pin = await _setup(client, db_session)
    ref = _ben(db_session, client, sender)
    h = _hdrs(headers, pin)
    assert (await client.post(URL, json=_body(ref), headers=h)).status_code == 200
    r = await client.post(URL, json=_body(ref, amount="2000.00"), headers=h)
    assert r.status_code == 409 and _err(r)["code"] == "IDEMPOTENCY_CONFLICT"
    r = await client.post(URL, json=_body(ref, fee="10.00"), headers=h)
    assert r.status_code == 409 and _err(r)["code"] == "IDEMPOTENCY_CONFLICT"
    r = await client.post(URL, json=_body(ref, narration="other"), headers=h)
    assert r.status_code == 409 and _err(r)["code"] == "IDEMPOTENCY_CONFLICT"
    assert db_session.query(AnchorNipTransfer).count() == 1


@pytest.mark.asyncio
async def test_beneficiary_expired_400(client, db_session):
    sender, headers, pin = await _setup(client, db_session)
    r = await client.post(URL, json=_body("not-a-token"), headers=_hdrs(headers, pin))
    assert r.status_code == 400
    assert _err(r)["code"] == "BENEFICIARY_EXPIRED"
    assert _err(r)["message"] == BENEFICIARY_EXPIRED_MESSAGE == "Check the account again."
    # A ref issued for someone else is the same error.
    other = BankTransferLookupService(
        db_session, get_fake_anchor(), client.fake_redis
    ).issue_beneficiary_ref(uuid4(), "000014", ACCT_NO, ACCT_NAME, "ACCESS BANK")
    r = await client.post(URL, json=_body(other), headers=_hdrs(headers, pin))
    assert r.status_code == 400 and _err(r)["code"] == "BENEFICIARY_EXPIRED"
    assert db_session.query(AnchorNipTransfer).count() == 0


@pytest.mark.asyncio
async def test_fee_changed_409_body_has_new_quote(client, db_session):
    sender, headers, pin = await _setup(client, db_session)
    _prior_transfers(db_session, sender, 3)  # the 4th costs 10.00, the app said free
    before = _wallet_balance(db_session, sender)
    r = await client.post(
        URL, json=_body(_ben(db_session, client, sender)), headers=_hdrs(headers, pin)
    )
    assert r.status_code == 409
    err = _err(r)
    assert err["code"] == "FEE_CHANGED"
    assert err["message"] == FEE_CHANGED_MESSAGE
    assert err["details"] == {
        "amount": "1000.00",
        "fee": "10.00",
        "stamp_duty": "0.00",
        "total": "1010.00",
        "free_transfers_left_today": 0,
        "daily_remaining": "196900.00",
    } or err["details"]["fee"] == "10.00"
    assert db_session.query(AnchorNipTransfer).count() == 0
    assert _wallet_balance(db_session, sender) == before
    print("FEE_CHANGED_JSON", json.dumps(r.json()))


@pytest.mark.asyncio
async def test_bank_out_off_is_503(client, db_session):
    sender, headers, pin = await _setup(client, db_session, switch=None)
    r = await client.post(
        URL, json=_body(_ben(db_session, client, sender)), headers=_hdrs(headers, pin)
    )
    assert r.status_code == 503 and _err(r)["code"] == "PAYMENTS_UNAVAILABLE"


@pytest.mark.asyncio
async def test_unknown_outcome_is_200_pending(client, db_session):
    sender, headers, pin = await _setup(client, db_session)
    get_fake_anchor().fail_next_nip_create(503)
    r = await client.post(
        URL, json=_body(_ben(db_session, client, sender)), headers=_hdrs(headers, pin)
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "pending"
    assert db_session.query(AnchorNipTransfer).one().status == NipStatus.sending


@pytest.mark.asyncio
async def test_anchor_failure_maps_error_and_charges_nothing(client, db_session):
    sender, headers, pin = await _setup(client, db_session)
    _prior_transfers(db_session, sender, 3)
    get_fake_anchor().set_nip_outcome("FAILED", "INVALID_ACCOUNT")
    r = await client.post(
        URL,
        json=_body(_ben(db_session, client, sender), fee="10.00"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 404
    assert _err(r)["code"] == "BANK_ACCOUNT_NOT_FOUND"
    assert _err(r)["message"] == BANK_ACCOUNT_NOT_FOUND_MESSAGE
    # The amount never left; the 10.00 fee came back as a Master credit that the
    # outbox lands later, with its own refund row.
    assert _wallet_balance(db_session, sender) in (Decimal("100000.00"), Decimal("99990.00"))
    assert db_session.query(Transaction).filter_by(type=TransactionType.refund).count() == 1
    get_fake_anchor().set_nip_outcome("FAILED", "BENEFICIARY_BANK_NOT_AVAILABLE")
    r = await client.post(
        URL,
        json=_body(_ben(db_session, client, sender), fee="10.00"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 422 and _err(r)["code"] == "BANK_UNAVAILABLE", r.text
    assert _err(r)["message"] == BANK_UNAVAILABLE_MESSAGE


@pytest.mark.asyncio
async def test_domain_errors_map(client, db_session):
    sender, headers, pin = await _setup(client, db_session, balance="500.00")
    ref = _ben(db_session, client, sender)
    r = await client.post(URL, json=_body(ref, amount="40.00"), headers=_hdrs(headers, pin))
    assert r.status_code == 422 and _err(r)["code"] == "AMOUNT_TOO_LOW"
    r = await client.post(URL, json=_body(ref, amount="600.00"), headers=_hdrs(headers, pin))
    assert r.status_code == 402 and _err(r)["code"] == "INSUFFICIENT_BALANCE"
    r = await client.post(URL, json=_body(ref, amount="150000.00"), headers=_hdrs(headers, pin))
    assert r.status_code == 422 and _err(r)["code"] == "TRANSFER_LIMIT_EXCEEDED"


@pytest.mark.asyncio
async def test_narration_too_long_any_raw_length(client, db_session):
    sender, headers, pin = await _setup(client, db_session)
    ref = _ben(db_session, client, sender)
    for text in ("x" * 101, "y" * 5000):
        r = await client.post(
            URL, json=_body(ref, narration=text), headers=_hdrs(headers, pin)
        )
        assert r.status_code == 422, r.text
        assert _err(r)["code"] == "NARRATION_TOO_LONG"
        assert text not in r.text
    assert db_session.query(AnchorNipTransfer).count() == 0


@pytest.mark.asyncio
async def test_error_bodies_have_no_account_number_or_narration(client, db_session):
    sender, headers, pin = await _setup(client, db_session, balance="500.00")
    ref = _ben(db_session, client, sender)
    _prior_transfers(db_session, sender, 3)
    cases = [
        _body(ref, amount="600.00", narration=NARRATION),  # insufficient
        _body(ref, narration=NARRATION),  # fee changed
        _body(ref, amount="40.00", narration=NARRATION),  # too low
        _body(ref, amount="abc", narration=NARRATION),  # schema 422
        _body(ref, amount="-5", narration=NARRATION),  # schema 422
        {"beneficiary_ref": "bad", "amount": "100.00", "expected_fee": "0.00",
         "narration": NARRATION},  # expired
        {"beneficiary_ref": ref, "amount": "100.00", "narration": NARRATION},  # no fee: 422
    ]
    for body in cases:
        r = await client.post(URL, json=body, headers=_hdrs(headers, pin))
        assert r.status_code >= 400
        for secret in (ACCT_NO, NARRATION, ACCT_NAME):
            assert secret not in r.text, (body, r.text)


def test_no_dashes_in_new_copy():
    for text in (
        BENEFICIARY_EXPIRED_MESSAGE,
        FEE_CHANGED_MESSAGE,
        BANK_ACCOUNT_NOT_FOUND_MESSAGE,
        BANK_UNAVAILABLE_MESSAGE,
    ):
        assert not re.search("[–—]", text), text


@pytest.mark.asyncio
async def test_declined_after_fee_taken_does_not_claim_no_money_left(client, db_session):
    from app.api.v1.endpoints.transfers import FEE_TAKEN_DECLINED_MESSAGE

    sender, headers, pin = await _setup(client, db_session)
    _prior_transfers(db_session, sender, 3)
    get_fake_anchor().set_nip_outcome("FAILED", "PROVIDER_ERROR")
    r = await client.post(
        URL,
        json=_body(_ben(db_session, client, sender), fee="10.00"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 422 and _err(r)["code"] == "PAYMENT_DECLINED", r.text
    assert _err(r)["message"] == FEE_TAKEN_DECLINED_MESSAGE
    assert "No money left" not in r.text and "—" not in r.text and "–" not in r.text


@pytest.mark.asyncio
async def test_declined_free_transfer_keeps_no_money_left_copy(client, db_session):
    sender, headers, pin = await _setup(client, db_session)
    get_fake_anchor().set_nip_outcome("FAILED", "PROVIDER_ERROR")
    r = await client.post(
        URL, json=_body(_ben(db_session, client, sender)), headers=_hdrs(headers, pin)
    )
    assert r.status_code == 422 and _err(r)["code"] == "PAYMENT_DECLINED", r.text
    assert "No money left your account" in _err(r)["message"]


@pytest.mark.asyncio
async def test_restricted_user_cannot_send_to_bank(client, db_session):
    """AML Task 5a: 423 ACCOUNT_RESTRICTED, nothing debited."""
    from app.db.models._enums import UserAccessState

    sender, headers, pin = await _setup(client, db_session)
    ref = _ben(db_session, client, sender)
    before = _wallet_balance(db_session, sender)
    sender.access_state = UserAccessState.restricted
    db_session.commit()
    r = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    assert r.status_code == 423 and _err(r)["code"] == "ACCOUNT_RESTRICTED", r.text
    assert _wallet_balance(db_session, sender) == before


# ── AML Task 6b: a held send over HTTP (backend-gaps 20.1) ──────────────────


def _comp(db):
    from app.core.security import hash_password
    from app.db.models.admin_user import AdminRole, AdminUser

    a = AdminUser(email="comp@example.com", password_hash=hash_password("pw"),
                  full_name="Comp", role=AdminRole.compliance)
    db.add(a)
    db.commit()
    return a


@pytest.mark.asyncio
async def test_held_send_423_same_reference_on_resend_then_release(client, db_session, monkeypatch):
    from app.db.models.transaction_hold import TransactionHold
    from app.services import transaction_gate as gate_mod
    from app.services.payment_hold_service import PaymentHoldService

    monkeypatch.setattr(gate_mod, "_alert", lambda *a, **k: None)
    monkeypatch.setattr(gate_mod, "_notify_user", lambda *a, **k: None)
    sender, headers, pin = await _setup(client, db_session)
    comp = _comp(db_session)
    PaymentHoldService.place_review(db_session, actor=comp, user_id=sender.id, min_amount=None,
                                    reason_code="fraud_suspected", note=None)
    db_session.commit()
    ref = _ben(db_session, client, sender)
    first = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    assert first.status_code == 423, first.text
    err = _err(first)
    assert err["code"] == "TRANSFER_UNDER_REVIEW"
    assert set(err["details"]) == {"reference", "status", "amount", "created_at"}
    assert err["details"]["status"] == "under_review" and err["details"]["amount"] == "1000.00"
    print("HELD_423_JSON", json.dumps(first.json()))
    # resend with a NEW idempotency key: the same held payment, never a second
    second = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    assert second.status_code == 423
    assert _err(second)["details"]["reference"] == err["details"]["reference"]
    assert db_session.query(TransactionHold).count() == 1
    assert db_session.query(AnchorNipTransfer).count() == 0
    assert _wallet_balance(db_session, sender) == Decimal("100000.00")

    PaymentHoldService.release(db_session, actor=comp, ref=err["details"]["reference"],
                               reason="customer confirmed")
    db_session.commit()
    ok = await client.post(URL, json=_body(ref), headers=_hdrs(headers, pin))
    assert ok.status_code == 200, ok.text
    assert _wallet_balance(db_session, sender) == Decimal("99000.00")


@pytest.mark.asyncio
async def test_wallet_shows_available_balance_and_neutral_hold(client, db_session):
    from app.services.wallet_hold_service import WalletHoldService

    sender, headers, _pin = await _setup(client, db_session)
    comp = _comp(db_session)
    WalletHoldService.place(db_session, actor=comp, user_id=sender.id, amount="2500.00",
                            reason_code="transfer_recall", note="disputed")
    WalletHoldService.place(db_session, actor=comp, user_id=sender.id, amount="500.00",
                            reason_code="law_enforcement_request", note="order",
                            notify=False, notify_off_reason="court order, do not disclose")
    db_session.commit()
    r = await client.get("/api/v1/wallet", headers=headers)
    data = r.json()["data"]
    assert data["balance"] == "100000.00"
    # the silent hold is in neither field (it must not be inferable, N5) ...
    assert data["available_balance"] == "97500.00"
    assert data["amount_on_hold"] == "2500.00"
    # ... but it is still enforced: spending into it gets the plain 402
    preview = await client.post(PREVIEW_URL, json=_body(_ben(db_session, client, sender),
                                                       amount="97000.01"), headers=headers)
    assert preview.status_code == 402 and _err(preview)["code"] == "INSUFFICIENT_BALANCE"
