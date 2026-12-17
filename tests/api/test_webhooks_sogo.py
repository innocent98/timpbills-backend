"""API tests for POST /webhooks/sogo (signed, deduped, money path)."""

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
from app.db.models.webhook_event import WebhookEvent
from app.integrations.email.fake import FakeEmailClient
from app.main import app
from app.services.token_store import RedisTokenStore

import tests.e2e.test_auth_full_flows as _e2e_mod
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

_test_email_client = FakeEmailClient()
_SECRET = "test-sogo-webhook-secret"
URL = "/api/v1/webhooks/sogo"
PRICE = Decimal("40850.00")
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
        type=TransactionType.gift_card,
        status=TransactionStatus.processing,
        amount=PRICE,
        fee=Decimal("0.00"),
        meta={"service_id": "gift_card", "brand": "Amazon", "sogo_idempotency_key": IDEM},
    )
    db.add(tx)
    db.commit()
    db.refresh(tx)
    return user, tx


def _body(event="transaction.completed", *, eid=None, key=IDEM, ref="SBXGC1", extra=None) -> bytes:
    data = {"idempotency_key": key, "reference": ref, "status": "completed"}
    data.update(extra or {})
    return json.dumps({"id": eid or uuid.uuid4().hex, "event": event, "data": data}).encode()


def _sig(body: bytes, secret: str = _SECRET) -> dict:
    mac = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {"X-Sogo-Signature-256": f"sha256={mac}"}


async def _post(client, body: bytes):
    return await client.post(URL, content=body, headers=_sig(body))


def _refunds(db):
    return db.query(Transaction).filter_by(type=TransactionType.refund).all()


@pytest.mark.asyncio
async def test_bad_signature_401(client):
    body = _body()
    r = await client.post(URL, content=body, headers=_sig(body, "wrong"))
    assert r.status_code == 401
    r = await client.post(URL, content=body)
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_unset_secret_500(client, monkeypatch):
    monkeypatch.setattr(settings, "SOGO_WEBHOOK_SECRET", None)
    body = _body()
    r = await client.post(URL, content=body, headers=_sig(body))
    assert r.status_code == 500
    assert r.json() == {"error": "not_configured"}


@pytest.mark.asyncio
async def test_ping_200(client):
    body = json.dumps({"event": "ping"}).encode()
    r = await _post(client, body)
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_completed_marks_success(client, db_session, enqueued):
    _, tx = await _seed_tx(client, db_session)
    r = await _post(client, _body())
    assert r.status_code == 200
    assert r.json()["data"] == {"ok": True, "outcome": "completed"}
    db_session.expire_all()
    tx = db_session.get(Transaction, tx.id)
    assert tx.status is TransactionStatus.success
    assert tx.meta["codes_status"] == "pending"
    assert enqueued == [tx.reference]
    ev = db_session.query(WebhookEvent).filter_by(provider="sogo").one()
    assert ev.processed is True


@pytest.mark.asyncio
async def test_duplicate_event_deduped(client, db_session, enqueued):
    await _seed_tx(client, db_session)
    body = _body(eid="evt-dup")
    assert (await _post(client, body)).status_code == 200
    r = await _post(client, body)
    assert r.status_code == 200
    assert r.json()["data"]["deduped"] is True
    assert db_session.query(WebhookEvent).filter_by(provider="sogo").count() == 1
    assert len(enqueued) == 1


@pytest.mark.asyncio
async def test_failed_refunds_once(client, db_session):
    user, tx = await _seed_tx(client, db_session)
    r = await _post(client, _body("transaction.failed"))
    assert r.json()["data"]["outcome"] == "refunded"
    r = await _post(client, _body("transaction.refunded"))
    assert r.json()["data"]["outcome"] == "already_processed"
    assert len(_refunds(db_session)) == 1
    db_session.expire_all()
    bal = db_session.query(Wallet).filter_by(user_id=user.id).one().balance
    assert bal == Decimal("1000.00") + PRICE


@pytest.mark.asyncio
async def test_unknown_reference_200(client, db_session):
    r = await _post(client, _body(key="nope", ref="nope"))
    assert r.status_code == 200
    assert r.json()["data"]["note"] == "unknown_reference"


@pytest.mark.asyncio
async def test_lookup_by_sogo_reference_fallback(client, db_session, enqueued):
    _, tx = await _seed_tx(client, db_session)
    tx.meta = {"service_id": "gift_card", "sogo_reference": "SBXGC77"}
    db_session.commit()
    r = await _post(client, _body(key="other-key", ref="SBXGC77"))
    assert r.json()["data"]["outcome"] == "completed"


@pytest.mark.asyncio
async def test_stored_raw_has_no_codes(client, db_session, enqueued):
    await _seed_tx(client, db_session)
    codes = [{"code": "SECRET-CODE-9999", "pin": "ZQ-4321"}]
    await _post(client, _body(extra={"gift_card_codes": codes}))
    ev = db_session.query(WebhookEvent).filter_by(provider="sogo").one()
    assert "SECRET-CODE-9999" not in json.dumps(ev.raw)
    assert "ZQ-4321" not in json.dumps(ev.raw)


async def _balance(db, user):
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).one().balance


@pytest.mark.asyncio
async def test_kyc_cap_422_then_same_event_retry_refunds_once(client, db_session, monkeypatch):
    from app.services.wallet_service import KycCapExceeded, WalletService

    user, tx = await _seed_tx(client, db_session)
    real_credit = WalletService.credit
    state = {"fail": True}

    def credit(self, *a, **kw):
        if state["fail"]:
            raise KycCapExceeded("cap")
        return real_credit(self, *a, **kw)

    monkeypatch.setattr(WalletService, "credit", credit)
    body = _body("transaction.failed", eid="evt-cap")
    r = await _post(client, body)
    assert r.status_code == 422
    assert _refunds_count(db_session) == 0
    db_session.expire_all()
    assert tx.status is TransactionStatus.processing  # nothing committed
    state["fail"] = False
    r = await _post(client, body)
    assert r.status_code == 200
    assert r.json()["data"]["outcome"] == "refunded"
    assert _refunds_count(db_session) == 1
    assert await _balance(db_session, user) == Decimal("1000.00") + PRICE
    ev = db_session.query(WebhookEvent).filter_by(provider_event_id="sogo:evt-cap").one()
    assert ev.processed is True
    r = await _post(client, body)
    assert r.json()["data"]["deduped"] is True
    assert _refunds_count(db_session) == 1


def _refunds_count(db):
    db.expire_all()
    return len(_refunds(db))


@pytest.mark.asyncio
async def test_heal_via_webhook_failed_without_refund(client, db_session):
    user, tx = await _seed_tx(client, db_session)
    from app.services.transaction_service import TransactionService

    TransactionService(db=db_session).transition(
        tx, to_status=TransactionStatus.failed, reason="crash"
    )
    assert _refunds_count(db_session) == 0
    r = await _post(client, _body("transaction.cancelled"))
    assert r.json()["data"]["outcome"] == "refund_healed"
    assert _refunds_count(db_session) == 1
    assert await _balance(db_session, user) == Decimal("1000.00") + PRICE


@pytest.mark.asyncio
async def test_invalid_state_transition_race_returns_200(client, db_session, monkeypatch):
    from app.services.gift_card_service import GiftCardFinaliser
    from app.services.transaction_service import InvalidStateTransition

    await _seed_tx(client, db_session)

    def boom(self, *a, **kw):
        raise InvalidStateTransition("race")

    monkeypatch.setattr(GiftCardFinaliser, "apply_sogo_status", boom)
    r = await _post(client, _body())
    assert r.status_code == 200
    assert r.json()["data"]["outcome"] == "already_processed"
    ev = db_session.query(WebhookEvent).filter_by(provider="sogo").one()
    assert ev.processed is True


@pytest.mark.asyncio
async def test_unknown_event_type_ignored(client, db_session):
    _, tx = await _seed_tx(client, db_session)
    r = await _post(client, _body("transaction.created"))
    assert r.status_code == 200
    assert r.json()["data"]["note"] == "ignored_event"
    db_session.expire_all()
    assert db_session.get(Transaction, tx.id).status is TransactionStatus.processing


@pytest.mark.asyncio
async def test_event_id_is_namespaced_against_other_providers(client, db_session, enqueued):
    """m7: a Paystack-style id equal to the Sogo id must not swallow the event."""
    from app.db.models.webhook_event import WebhookEvent

    db_session.add(
        WebhookEvent(provider="paystack", provider_event_id="evt-1", event_type="x", raw={})
    )
    db_session.commit()
    await _seed_tx(client, db_session)
    r = await _post(client, _body(eid="evt-1"))
    assert r.status_code == 200
    assert r.json()["data"].get("deduped") is not True
    ev = db_session.query(WebhookEvent).filter_by(provider="sogo").one()
    assert ev.provider_event_id == "sogo:evt-1"


@pytest.mark.asyncio
async def test_invalid_state_transition_rolls_back_staged_work(client, db_session, monkeypatch):
    """m2: nothing staged before the race is committed with `processed`."""
    from app.services.gift_card_service import GiftCardFinaliser
    from app.services.transaction_service import InvalidStateTransition

    user, tx = await _seed_tx(client, db_session)

    def boom(self, tx, *a, **kw):
        self._stage_refund(tx, "staged")
        raise InvalidStateTransition("race")

    monkeypatch.setattr(GiftCardFinaliser, "apply_sogo_status", boom)
    r = await _post(client, _body())
    assert r.status_code == 200
    assert _refunds_count(db_session) == 0
    assert await _balance(db_session, user) == Decimal("1000.00")
    ev = db_session.query(WebhookEvent).filter_by(provider="sogo").one()
    assert ev.processed is True
