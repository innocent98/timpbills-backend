"""POST /webhooks/anchor money in: IP allow-list, confirm-then-credit, reprocess."""

import base64
import hashlib
import hmac
import json
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import event

from app.api.deps import get_db
from app.core.config import Settings, settings
from app.core.limiter import limiter
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.models.webhook_event import WebhookEvent
from app.integrations.anchor.factory import get_fake_anchor, reset_fake_anchor
from app.main import app
from app.services import anchor_inbound_service

_SECRET = "test-anchor-webhook-secret"
URL = "/api/v1/webhooks/anchor"
DEP = "dep-acct-0001"


@pytest.fixture(autouse=True)
def _sqlite_real_savepoints(db_session):
    """Same recipe as test_anchor_inbound_service: real SAVEPOINTs on SQLite."""
    engine = db_session.get_bind()
    raw = engine.raw_connection()
    raw.driver_connection.isolation_level = None
    raw.close()

    @event.listens_for(engine, "begin")
    def _begin(conn):
        conn.exec_driver_sql("BEGIN")

    yield
    event.remove(engine, "begin", _begin)


@pytest.fixture
def fake():
    reset_fake_anchor()
    return get_fake_anchor()


@pytest_asyncio.fixture
async def client(db_session, monkeypatch, fake):
    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    monkeypatch.setattr(settings, "ANCHOR_WEBHOOK_SECRET", _SECRET)
    monkeypatch.setattr(settings, "ANCHOR_WEBHOOK_ALLOWED_IPS", "18.133.55.102,127.0.0.1")
    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    limiter.enabled = True
    app.dependency_overrides.clear()


@pytest.fixture
def notified(monkeypatch):
    calls = []
    monkeypatch.setattr(
        anchor_inbound_service, "dispatch_money_received", lambda r: calls.append(r), raising=True
    )
    from app.api.v1.endpoints import webhooks

    monkeypatch.setattr(webhooks, "dispatch_money_received", lambda r: calls.append(r))
    return calls


def _user(db):
    user = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Grace Obi",
        password_hash="x",
        kyc_level=KycLevel.tier_1,
    )
    db.add(user)
    db.commit()
    db.add(
        AnchorAccount(
            user_id=user.id,
            status=AnchorAccountStatus.active,
            deposit_account_id=DEP,
            account_number="5500000001",
        )
    )
    db.add(Wallet(user_id=user.id, balance=Decimal("0.00"), balance_cap=Decimal("300000.00")))
    db.commit()
    return user


def _bare(transfer_id: str, eid: str = "ev-1", etype: str = "nip.inbound.completed") -> dict:
    return {
        "id": eid,
        "type": etype,
        "attributes": {"createdAt": "2024-10-15T13:47:08.012431205"},
        "relationships": {
            "transfer": {"data": {"id": transfer_id, "type": "InboundNIPTransfer"}},
            "account": {"data": {"id": DEP, "type": "DepositAccount"}},
        },
    }


def _wrapped(transfer_id: str, eid: str = "ev-w") -> dict:
    # Shape of docs/fe-integration-captures/anchor/01-...json (createdAt is an array).
    return {
        "data": {
            "id": eid,
            "type": "nip.inbound.completed",
            "attributes": {"createdAt": [2026, 12, 2, 9, 7, 4, 698881438]},
            "relationships": {
                "account": {"data": {"id": DEP, "type": "DepositAccount"}},
                "transfer": {"data": {"id": transfer_id, "type": "InboundNIPTransfer"}},
            },
        },
        "included": [],
    }


def _post(client, payload: dict, *, secret: str = _SECRET):
    body = json.dumps(payload).encode()
    hexd = hmac.new(secret.encode(), body, hashlib.sha1).hexdigest()
    sig = {"x-anchor-signature": base64.b64encode(hexd.encode()).decode()}
    return client.post(URL, content=body, headers=sig)


def _rows(db):
    db.expire_all()
    return db.query(WebhookEvent).filter_by(provider="anchor").all()


def _bal(db, user):
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).one().balance


@pytest.mark.asyncio
async def test_disallowed_ip_403_before_db_write(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_WEBHOOK_ALLOWED_IPS", "18.133.55.102")
    r = await _post(client, _bare("t-1"))
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "FORBIDDEN_SOURCE"
    assert _rows(db_session) == []


@pytest.mark.asyncio
async def test_disallowed_ip_logs_ip_only(client, db_session, monkeypatch):
    from app.api.v1.endpoints import webhooks

    monkeypatch.setattr(settings, "ANCHOR_WEBHOOK_ALLOWED_IPS", "18.133.55.102")
    msgs = []
    monkeypatch.setattr(webhooks.log, "warning", lambda *a, **k: msgs.append(a))
    await _post(client, _bare("t-1"))
    assert any("127.0.0.1" in str(m) for m in msgs)


@pytest.mark.asyncio
async def test_allowed_ip_credits_via_fetch(client, db_session, fake, notified):
    user = _user(db_session)
    iid = fake.add_inbound(DEP, 100000)
    r = await _post(client, _bare(iid))
    assert r.status_code == 200
    assert _bal(db_session, user) == Decimal("1000.00")
    (row,) = _rows(db_session)
    assert row.processed is True
    assert len(notified) == 1


@pytest.mark.asyncio
async def test_wrapped_envelope_credits(client, db_session, fake):
    user = _user(db_session)
    iid = fake.add_inbound(DEP, 250000)
    r = await _post(client, _wrapped(iid))
    assert r.status_code == 200
    assert _bal(db_session, user) == Decimal("2500.00")
    assert _rows(db_session)[0].processed is True


@pytest.mark.asyncio
async def test_signature_alone_never_credits(client, db_session, fake):
    user = _user(db_session)
    r = await _post(client, _bare("no-such-transfer-anc_inb_trsf"))
    assert r.status_code == 200
    assert _bal(db_session, user) == Decimal("0.00")
    (row,) = _rows(db_session)
    assert row.processed is False
    assert row.last_error == "not_found"
    assert row.attempts == 1


@pytest.mark.asyncio
async def test_redelivery_of_unprocessed_row_reprocesses(client, db_session, fake, notified):
    user = _user(db_session)
    iid = fake.add_inbound(DEP, 100000)
    fake.fail_next(503)
    r1 = await _post(client, _bare(iid))
    assert r1.status_code == 200
    assert "deduped" not in r1.json()["data"]
    assert _bal(db_session, user) == Decimal("0.00")
    (row,) = _rows(db_session)
    assert row.processed is False and row.attempts == 1
    assert row.last_error == "AnchorUnavailable"

    r2 = await _post(client, _bare(iid))
    assert r2.status_code == 200
    assert "deduped" not in r2.json()["data"]
    assert _bal(db_session, user) == Decimal("1000.00")
    assert _rows(db_session)[0].processed is True
    assert len(notified) == 1


@pytest.mark.asyncio
async def test_duplicate_delivery_of_processed_row_deduped(client, db_session, fake, notified):
    user = _user(db_session)
    iid = fake.add_inbound(DEP, 100000)
    await _post(client, _bare(iid))
    r = await _post(client, _bare(iid))
    assert r.status_code == 200
    assert r.json()["data"]["deduped"] is True
    assert _bal(db_session, user) == Decimal("1000.00")
    assert db_session.query(Transaction).count() == 1
    assert len(notified) == 1


@pytest.mark.asyncio
async def test_completed_event_but_pending_transfer_stays_replayable(client, db_session, fake):
    user = _user(db_session)
    iid = fake.add_inbound(DEP, 100000, status="PENDING")
    r = await _post(client, _bare(iid))
    assert r.status_code == 200
    assert _bal(db_session, user) == Decimal("0.00")
    (row,) = _rows(db_session)
    assert row.processed is False
    assert row.last_error == "not_completed"
    assert row.attempts == 1


@pytest.mark.asyncio
async def test_received_event_stored_no_credit(client, db_session, fake):
    user = _user(db_session)
    iid = fake.add_inbound(DEP, 100000)
    r = await _post(client, _bare(iid, etype="nip.inbound.received"))
    assert r.status_code == 200
    assert _bal(db_session, user) == Decimal("0.00")
    (row,) = _rows(db_session)
    assert row.event_type == "nip.inbound.received"
    assert row.processed is False
    assert row.attempts == 0


@pytest.mark.asyncio
async def test_handler_failure_still_200_and_attempts_incremented(client, db_session, fake):
    _user(db_session)
    iid = fake.add_inbound(DEP, 100000)
    fake.fail_next(503)
    assert (await _post(client, _bare(iid))).status_code == 200
    fake.fail_next(503)
    assert (await _post(client, _bare(iid))).status_code == 200
    (row,) = _rows(db_session)
    assert row.processed is False
    assert row.attempts == 2


@pytest.mark.asyncio
async def test_unknown_account_marks_processed(client, db_session, fake, notified):
    iid = fake.add_inbound("some-other-account", 100000)
    r = await _post(client, _bare(iid))
    assert r.status_code == 200
    (row,) = _rows(db_session)
    assert row.processed is True
    assert notified == []


@pytest.mark.asyncio
async def test_missing_transfer_id_is_noop_processed(client, db_session):
    payload = {"id": "ev-x", "type": "nip.inbound.completed", "relationships": {}}
    assert (await _post(client, payload)).status_code == 200
    assert _rows(db_session)[0].processed is True


@pytest.mark.asyncio
async def test_money_received_dispatched_once_after_commit(client, db_session, fake, monkeypatch):
    from app.api.v1.endpoints import webhooks

    user = _user(db_session)
    iid = fake.add_inbound(DEP, 100000)
    seen = []

    def _spy(result):
        # By dispatch time the credit and processed flag are committed.
        db_session.expire_all()
        seen.append(
            (
                _bal(db_session, user),
                [r.processed for r in _rows(db_session)],
                result.amount,
            )
        )

    monkeypatch.setattr(webhooks, "dispatch_money_received", _spy)
    await _post(client, _bare(iid))
    await _post(client, _bare(iid))  # processed duplicate: no second dispatch
    assert seen == [(Decimal("1000.00"), [True], Decimal("1000.00"))]


def test_prod_with_empty_allowlist_refuses_start():
    base = {
        "SECRET_KEY": "s",
        "DATABASE_URL": "sqlite:///:memory:",
        "FORCE_FAKE_PROVIDERS": False,
        "DOJAH_API_KEY": "k",
        "TERMII_API_KEY": "tm-key",
        "RESEND_API_KEY": "re-key",
        "ENVIRONMENT": "production",
        "ANCHOR_OWN_BANK_CODE": "999999",  # placeholder, not a real bank
        "ITEM_ENCRYPTION_KEYS": "k1:QUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUE=",  # placeholder test key, not a secret
    }
    with pytest.raises(ValidationError, match="ANCHOR_WEBHOOK_ALLOWED_IPS"):
        Settings(**base, ANCHOR_WEBHOOK_ALLOWED_IPS="")
    with pytest.raises(ValidationError, match="ANCHOR_WEBHOOK_ALLOWED_IPS"):
        Settings(**base, ANCHOR_WEBHOOK_ALLOWED_IPS=" , not-an-ip")
    ok = Settings(**base)
    assert ok.anchor_webhook_allowed_ips() == {"18.133.55.102"}
    # dev/test may run with an empty list (everything is then refused).
    Settings(**{**base, "ENVIRONMENT": "test"}, ANCHOR_WEBHOOK_ALLOWED_IPS="")


@pytest.mark.asyncio
async def test_ipv4_mapped_ipv6_peer_matches_allow_list(client, db_session, monkeypatch):
    from types import SimpleNamespace

    from app.api.v1.endpoints.webhooks import _client_ip

    req = SimpleNamespace(client=SimpleNamespace(host="::ffff:18.133.55.102"))
    assert _client_ip(req) == "18.133.55.102"
    assert _client_ip(SimpleNamespace(client=SimpleNamespace(host="2001:db8::1"))) == "2001:db8::1"
    assert _client_ip(SimpleNamespace(client=None)) is None


@pytest.mark.asyncio
async def test_race_lost_keeps_row_unprocessed_attempts_one(client, db_session, monkeypatch):
    from app.api.v1.endpoints import webhooks

    def lost(db, p):
        raise anchor_inbound_service.InboundRaceLost("t-1")

    monkeypatch.setitem(webhooks.ANCHOR_EVENT_HANDLERS, "nip.inbound.completed", lost)
    r = await _post(client, _bare("t-1"))
    assert r.status_code == 200
    (row,) = _rows(db_session)
    assert row.processed is False
    assert row.attempts == 1
    assert row.last_error == "InboundRaceLost"


@pytest.mark.asyncio
async def test_duplicate_without_visible_row_is_500_not_deduped(client, db_session, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    original = db_session.commit
    state = {"n": 0}

    def commit():
        state["n"] += 1
        if state["n"] == 1:
            raise IntegrityError("x", {}, Exception("dup"))
        return original()

    monkeypatch.setattr(db_session, "commit", commit)
    r = await _post(client, _bare("t-1"))
    assert r.status_code == 500, r.text


@pytest.mark.asyncio
async def test_live_delivery_records_credit_source_webhook(client, db_session, fake):
    _user(db_session)
    iid = fake.add_inbound(DEP, 100000)
    await _post(client, _bare(iid))
    assert db_session.query(Transaction).one().meta["credit_source"] == "webhook"


# ── transaction.created: a bank transfer into a virtual NUBAN (Payment path) ──


def _txn_created(txn_id: str, eid: str = "ev-tc") -> dict:
    # Shape of docs/fe-integration-captures/anchor-phase3-staging/13-...json.
    return {
        "data": {
            "id": eid,
            "type": "transaction.created",
            "attributes": {"createdAt": "2026-12-03T14:50:31.2"},
            "relationships": {
                "account": {"data": {"id": DEP, "type": "DepositAccount"}},
                "transaction": {"data": {"id": txn_id, "type": "NIPTransaction"}},
            },
        },
        "included": [],
    }


@pytest.mark.asyncio
async def test_transaction_created_credits_via_fetches(client, db_session, fake, notified):
    user = _user(db_session)
    pid = fake.add_payment(DEP, 10000)
    r = await _post(client, _txn_created(fake.transaction_id_for(pid)))
    assert r.status_code == 200
    assert _bal(db_session, user) == Decimal("100.00")
    (row,) = _rows(db_session)
    assert row.processed is True and row.last_error is None
    assert len(notified) == 1
    tx = db_session.query(Transaction).one()
    assert tx.meta["anchor_payment_id"] == pid
    assert tx.meta["credit_source"] == "webhook"


@pytest.mark.asyncio
async def test_transaction_created_redelivery_and_new_event_id_credit_once(
    client, db_session, fake, notified
):
    user = _user(db_session)
    pid = fake.add_payment(DEP, 10000)
    tid = fake.transaction_id_for(pid)
    await _post(client, _txn_created(tid, "ev-a"))
    again = await _post(client, _txn_created(tid, "ev-a"))  # same event redelivered
    assert again.json()["data"]["deduped"] is True
    await _post(client, _txn_created(tid, "ev-b"))  # new event id, same transaction
    assert _bal(db_session, user) == Decimal("100.00")
    assert db_session.query(Transaction).count() == 1
    assert [r.processed for r in _rows(db_session)] == [True, True]
    assert len(notified) == 1


@pytest.mark.asyncio
async def test_transaction_created_unsettled_stays_unprocessed_then_credits(
    client, db_session, fake, notified
):
    user = _user(db_session)
    pid = fake.add_payment(DEP, 10000, settled=False)
    tid = fake.add_transaction(DEP, 10000, payment_id=pid)
    await _post(client, _txn_created(tid))
    (row,) = _rows(db_session)
    assert row.processed is False
    assert row.last_error == "not_completed" and row.attempts == 1
    assert _bal(db_session, user) == Decimal("0.00")
    fake.settle_payment(pid)
    await _post(client, _txn_created(tid))  # redelivery reprocesses
    assert _rows(db_session)[0].processed is True
    assert _bal(db_session, user) == Decimal("100.00")
    assert len(notified) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        ("unknown_account", "ignored:unknown_account"),
        ("book", "ignored:not_payment_settlement"),
        ("missing", "ignored:not_found"),
        ("mismatch", "ignored:amount_mismatch"),
    ],
)
async def test_transaction_created_ignored_cases_are_processed_with_reason(
    client, db_session, fake, notified, setup, reason
):
    user = _user(db_session)
    if setup == "unknown_account":
        pid = fake.add_payment("probe-anc_acc", 10000)
        tid = fake.transaction_id_for(pid)
    elif setup == "book":
        tid = fake.add_transaction(DEP, 5000, type="BookTransaction", direction="Debit")
    elif setup == "missing":
        tid = "nope-anc_txn"
    else:
        pid = fake.add_payment(DEP, 10000)
        fake._payments[pid].settlements[0].settled_amount_kobo = 5
        tid = fake.transaction_id_for(pid)
    r = await _post(client, _txn_created(tid))
    assert r.status_code == 200
    (row,) = _rows(db_session)
    assert row.processed is True
    assert row.last_error == reason
    assert row.attempts == 0
    assert _bal(db_session, user) == Decimal("0.00")
    assert notified == []


@pytest.mark.asyncio
async def test_transaction_created_without_transaction_id_is_noop_processed(client, db_session):
    payload = {"data": {"id": "ev-x", "type": "transaction.created", "relationships": {}}}
    assert (await _post(client, payload)).status_code == 200
    assert _rows(db_session)[0].processed is True
