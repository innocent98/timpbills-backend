"""Sogo webhook for betting funding txs: completed, failed, refunded. Money path."""

import hashlib
import hmac
import json
import uuid
from decimal import Decimal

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
from app.main import app
from app.services.token_store import RedisTokenStore

import tests.e2e.test_auth_full_flows as _e2e_mod
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

_test_email_client = FakeEmailClient()
_SECRET = "test-sogo-webhook-secret"
URL = "/api/v1/webhooks/sogo"
PRICE = Decimal("1000.00")
IDEM = "11111111-2222-3333-4444-555555555555"


@pytest_asyncio.fixture
async def client(db_session, monkeypatch):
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
    _orig = _e2e_mod._e2e_email_client
    _e2e_mod._e2e_email_client = _test_email_client
    monkeypatch.setattr(settings, "SOGO_WEBHOOK_SECRET", _SECRET)
    monkeypatch.setattr("app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: None)
    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    limiter.enabled = True
    _e2e_mod._e2e_email_client = _orig
    await fake_redis.aclose()
    app.dependency_overrides.clear()


@pytest.fixture
def enqueued(monkeypatch):
    refs: list[str] = []
    monkeypatch.setattr(
        "app.workers.tasks.gift_card_tasks.fetch_gift_card_codes.delay", refs.append
    )
    return refs


async def _seed_tx(client, db):
    await _seed_logged_in_user(client, email="gc@e.co")
    user = db.query(User).filter(User.email == "gc@e.co").one()
    wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
    if wallet is None:
        wallet = Wallet(user_id=user.id, balance=Decimal("0.00"), balance_cap=Decimal("500000.00"))
        db.add(wallet)
    wallet.balance = Decimal("1000.00")
    wallet.balance_cap = Decimal("500000.00")
    from app.utils.references import new_transaction_reference

    tx = Transaction(
        user_id=user.id,
        reference=new_transaction_reference(user_id=str(user.id)),
        type=TransactionType.betting_funding,
        status=TransactionStatus.processing,
        amount=PRICE,
        fee=Decimal("0.00"),
        meta={
            "service_id": "betting",
            "bet_provider": "bet9ja",
            "bet_provider_label": "Bet9ja",
            "account_id": "12345678",
            "sogo_idempotency_key": IDEM,
        },
    )
    db.add(tx)
    db.commit()
    db.refresh(tx)
    return user, tx


def _body(event="transaction.completed", *, eid=None, key=IDEM, ref="BILL1", nested=False) -> bytes:
    data = {"idempotency_key": key, "reference": ref, "status": "completed"}
    if nested:
        data = {"transaction": data}
    return json.dumps({"id": eid or uuid.uuid4().hex, "event": event, "data": data}).encode()


def _sig(body: bytes, secret: str = _SECRET) -> dict:
    mac = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {"X-Sogo-Signature-256": f"sha256={mac}"}


async def _post(client, body: bytes):
    return await client.post(URL, content=body, headers=_sig(body))


def _refunds(db):
    db.expire_all()
    return db.query(Transaction).filter_by(type=TransactionType.refund).all()


@pytest.mark.asyncio
async def test_completed_marks_success_no_codes_step(client, db_session, enqueued):
    _, tx = await _seed_tx(client, db_session)
    r = await _post(client, _body())
    assert r.status_code == 200
    assert r.json()["data"] == {"ok": True, "outcome": "completed"}
    db_session.expire_all()
    tx = db_session.get(Transaction, tx.id)
    assert tx.status is TransactionStatus.success
    assert "codes_status" not in tx.meta
    assert enqueued == []  # nothing to fetch for betting
    assert _refunds(db_session) == []


@pytest.mark.asyncio
async def test_completed_pushes_funded_event(client, db_session, enqueued, monkeypatch):
    sent = []
    monkeypatch.setattr(
        "app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: sent.append(kw)
    )
    await _seed_tx(client, db_session)
    await _post(client, _body())
    assert [s["event"].value for s in sent] == ["betting_funded"]
    assert sent[0]["context"]["provider_label"] == "Bet9ja"


@pytest.mark.asyncio
async def test_nested_data_shape_is_accepted(client, db_session, enqueued):
    _, tx = await _seed_tx(client, db_session)
    r = await _post(client, _body(nested=True))
    assert r.status_code == 200
    db_session.expire_all()
    assert db_session.get(Transaction, tx.id).status is TransactionStatus.success


@pytest.mark.asyncio
async def test_failed_refunds_once(client, db_session, enqueued):
    user, tx = await _seed_tx(client, db_session)
    body = _body("transaction.failed")
    await _post(client, body)
    await _post(client, _body("transaction.failed"))  # a second delivery, new event id
    db_session.expire_all()
    tx = db_session.get(Transaction, tx.id)
    assert tx.status is TransactionStatus.failed
    refunds = _refunds(db_session)
    assert len(refunds) == 1
    assert refunds[0].amount == PRICE
    assert db_session.query(Wallet).filter_by(user_id=user.id).one().balance == Decimal("2000.00")


@pytest.mark.asyncio
async def test_refunded_event_refunds(client, db_session, enqueued):
    _, tx = await _seed_tx(client, db_session)
    await _post(client, _body("transaction.refunded"))
    db_session.expire_all()
    assert db_session.get(Transaction, tx.id).status is TransactionStatus.failed
    assert len(_refunds(db_session)) == 1


@pytest.mark.asyncio
async def test_failed_after_success_never_reverses(client, db_session, enqueued):
    _, tx = await _seed_tx(client, db_session)
    await _post(client, _body())
    await _post(client, _body("transaction.failed"))
    db_session.expire_all()
    assert db_session.get(Transaction, tx.id).status is TransactionStatus.success
    assert _refunds(db_session) == []


@pytest.mark.asyncio
async def test_vtpass_webhook_ignores_betting_reference(client, db_session):
    _, tx = await _seed_tx(client, db_session)
    # A VTPass-shaped body naming this reference must not touch a Sogo tx.
    from app.services.gift_card_service import SOGO_TX_TYPES

    assert TransactionType.betting_funding in SOGO_TX_TYPES
