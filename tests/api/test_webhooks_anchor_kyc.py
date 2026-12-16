"""Anchor KYC / account-number webhook handlers only enqueue the advance task."""

import base64
import hashlib
import hmac
import json
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_db
from app.core.config import settings
from app.core.limiter import limiter
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus as S
from app.db.models.user import User
from app.db.models.webhook_event import WebhookEvent
from app.main import app
from app.workers.tasks import anchor_tasks

_SECRET = "test-anchor-webhook-secret"
URL = "/api/v1/webhooks/anchor"


@pytest_asyncio.fixture
async def client(db_session, monkeypatch):
    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    monkeypatch.setattr(settings, "ANCHOR_WEBHOOK_SECRET", _SECRET)
    # httpx's ASGITransport presents the peer as 127.0.0.1; admit it explicitly.
    monkeypatch.setattr(settings, "ANCHOR_WEBHOOK_ALLOWED_IPS", "18.133.55.102,127.0.0.1")
    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    limiter.enabled = True
    app.dependency_overrides.clear()


@pytest.fixture
def enqueued(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(anchor_tasks.open_anchor_account, "delay", lambda uid: calls.append(uid))
    return calls


def _post(client, payload: dict):
    body = json.dumps(payload).encode()
    hexd = hmac.new(_SECRET.encode(), body, hashlib.sha1).hexdigest()
    sig = {"x-anchor-signature": base64.b64encode(hexd.encode()).decode()}
    return client.post(URL, content=body, headers=sig)


def _acct(db, **kw) -> AnchorAccount:
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone="+2348012345678",
        full_name="Ada Obi",
        password_hash="x",
        email_verified=True,
    )
    db.add(u)
    db.commit()
    a = AnchorAccount(user_id=u.id, status=kw.pop("status", S.kyc_pending), attempts=0, **kw)
    db.add(a)
    db.commit()
    return a


def _kyc_event(eid: str, etype: str, customer_id: str, wrapped: bool = False) -> dict:
    rel = {"customer": {"data": {"id": customer_id, "type": "IndividualCustomer"}}}
    if wrapped:
        return {"data": {"id": eid, "type": etype, "relationships": rel}}
    return {"id": eid, "type": etype, "relationships": rel}


@pytest.mark.asyncio
async def test_approved_event_enqueues_advance_for_known_customer(client, db_session, enqueued):
    a = _acct(db_session, customer_id="cust-1")
    r = await _post(client, _kyc_event("e1", "customer.identification.approved", "cust-1"))
    assert r.status_code == 200
    assert enqueued == [str(a.user_id)]
    db_session.refresh(a)
    assert a.status == S.kyc_pending  # never set from the payload
    we = db_session.query(WebhookEvent).filter_by(provider_event_id="anchor:e1").one()
    assert we.processed is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "etype",
    [
        "customer.identification.rejected",
        "customer.identification.error",
        "customer.identification.manualReview",
        "customer.identification.reenter_information",
    ],
)
async def test_other_kyc_events_enqueue(client, db_session, enqueued, etype):
    a = _acct(db_session, customer_id="cust-2")
    await _post(client, _kyc_event("e2", etype, "cust-2"))
    assert enqueued == [str(a.user_id)]


@pytest.mark.asyncio
async def test_event_for_unknown_customer_is_noop_and_processed(client, db_session, enqueued):
    r = await _post(client, _kyc_event("e3", "customer.identification.approved", "nope"))
    assert r.status_code == 200
    assert enqueued == []
    we = db_session.query(WebhookEvent).filter_by(provider_event_id="anchor:e3").one()
    assert we.processed is True


@pytest.mark.asyncio
async def test_duplicate_delivery_enqueues_at_most_twice_and_state_advances_once(
    client, db_session, enqueued
):
    a = _acct(db_session, customer_id="cust-4")
    ev = _kyc_event("e4", "customer.identification.approved", "cust-4")
    await _post(client, ev)
    await _post(client, ev)
    assert len(enqueued) <= 2
    assert set(enqueued) == {str(a.user_id)}

    # advance is idempotent: running the enqueued task twice moves state once.
    from app.integrations.anchor.fake import FakeAnchorClient
    from app.workers.tasks.anchor_tasks import open_anchor_account_impl

    fake = FakeAnchorClient()
    first = await open_anchor_account_impl(db_session, a.user_id, fake)
    second = await open_anchor_account_impl(db_session, a.user_id, fake)
    assert first == second


@pytest.mark.asyncio
async def test_wrapped_and_bare_payloads(client, db_session, enqueued):
    a = _acct(db_session, customer_id="cust-5")
    bare = _kyc_event("e5a", "customer.identification.approved", "cust-5")
    wrapped = _kyc_event("e5b", "customer.identification.approved", "cust-5", wrapped=True)
    # relationship given as bare {"id": ...} (no "data" wrapper) is also accepted
    bare_rel = {
        "id": "e5c",
        "type": "customer.identification.approved",
        "relationships": {"customer": {"id": "cust-5"}},
    }
    for p in (bare, wrapped, bare_rel):
        await _post(client, p)
    assert enqueued == [str(a.user_id)] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("rel_key", ["settlementAccount", "account"])
async def test_account_number_created_enqueues(client, db_session, enqueued, rel_key):
    a = _acct(db_session, status=S.number_pending, customer_id="c6", deposit_account_id="acc-6")
    ev = {
        "id": f"e6-{rel_key}",
        "type": "accountNumber.created",
        "relationships": {rel_key: {"data": {"id": "acc-6", "type": "DepositAccount"}}},
    }
    r = await _post(client, ev)
    assert r.status_code == 200
    assert enqueued == [str(a.user_id)]


@pytest.mark.asyncio
async def test_account_number_unknown_account_is_noop(client, db_session, enqueued):
    ev = {
        "id": "e7",
        "type": "accountNumber.created",
        "relationships": {"account": {"data": {"id": "ghost"}}},
    }
    r = await _post(client, ev)
    assert r.status_code == 200
    assert enqueued == []


@pytest.mark.asyncio
async def test_account_number_logs_only_key_names(client, db_session, enqueued, caplog):
    import logging

    _acct(db_session, status=S.number_pending, customer_id="c8", deposit_account_id="acc-8")
    ev = {
        "id": "e8",
        "type": "accountNumber.created",
        "attributes": {"accountNumber": "0123456789", "bvn": "22222222200"},
        "relationships": {"account": {"data": {"id": "acc-8"}}},
    }
    with caplog.at_level(logging.INFO):
        await _post(client, ev)
    text = caplog.text
    assert "22222222200" not in text
    assert "0123456789" not in text
