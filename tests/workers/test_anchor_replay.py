"""replay_anchor_events: re-run stored unprocessed money events."""

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import event

from app.core.config import settings
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.models.webhook_event import WebhookEvent
from app.integrations.anchor.factory import get_fake_anchor, reset_fake_anchor
from app.utils.masking import scrub_anchor_payload
from app.workers.tasks import anchor_tasks

DEP = "dep-acct-0001"


@pytest.fixture(autouse=True)
def _sqlite_real_savepoints(db_session):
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


@pytest.fixture
def notified(monkeypatch):
    from app.api.v1.endpoints import webhooks

    calls = []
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


def _stored(db, transfer_id, *, age=300, attempts=0, etype="nip.inbound.completed", n=None):
    raw = {
        "id": f"ev-{n or uuid4().hex[:6]}",
        "type": etype,
        "attributes": {"bvn": "123", "createdAt": [2026, 12, 2, 9, 7, 4, 1]},
        "relationships": {"transfer": {"data": {"id": transfer_id, "type": "InboundNIPTransfer"}}},
    }
    we = WebhookEvent(
        provider="anchor",
        provider_event_id=f"anchor:{raw['id']}",
        event_type=etype,
        raw=scrub_anchor_payload(raw),  # what the receiver actually stores
        processed=False,
        attempts=attempts,
    )
    db.add(we)
    db.commit()
    we.created_at = datetime.now(UTC) - timedelta(seconds=age)
    db.commit()
    return we


def _run(db):
    @contextmanager
    def scope():
        yield db

    return asyncio.run(anchor_tasks.replay_anchor_events_impl(scope))


def _bal(db, user):
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).one().balance


def test_replay_sweep_credits_after_fetch_timeout(db_session, fake, notified):
    user = _user(db_session)
    iid = fake.add_inbound(DEP, 100000)
    we = _stored(db_session, iid, attempts=1)
    assert _run(db_session) == 1
    assert _bal(db_session, user) == Decimal("1000.00")
    db_session.refresh(we)
    assert we.processed is True
    assert len(notified) == 1
    from app.db.models.transaction import Transaction

    assert db_session.query(Transaction).one().meta["credit_source"] == "replay"
    assert _run(db_session) == 0  # nothing left


def test_replay_skips_young_rows_and_exhausted_rows(db_session, fake):
    user = _user(db_session)
    a = fake.add_inbound(DEP, 100000)
    b = fake.add_inbound(DEP, 200000)
    c = fake.add_inbound(DEP, 300000)
    _stored(db_session, a, age=10)
    _stored(db_session, b, attempts=10)
    _stored(db_session, c, etype="nip.inbound.received")
    assert _run(db_session) == 0
    assert _bal(db_session, user) == Decimal("0.00")


def test_replay_from_scrubbed_raw_keeps_transfer_id(db_session, fake):
    user = _user(db_session)
    iid = fake.add_inbound(DEP, 100000)
    we = _stored(db_session, iid)
    assert "bvn" not in we.raw["attributes"]
    assert we.raw["relationships"]["transfer"]["data"]["id"] == iid
    assert _run(db_session) == 1
    assert _bal(db_session, user) == Decimal("1000.00")


def test_replay_failure_increments_and_logs_exhaustion_at_ten(db_session, fake, monkeypatch):
    from app.api.v1.endpoints import webhooks

    _user(db_session)
    iid = fake.add_inbound(DEP, 100000, status="PENDING")
    we = _stored(db_session, iid, attempts=9)
    errors = []
    monkeypatch.setattr(webhooks.log, "error", lambda *a, **k: errors.append(a))
    assert _run(db_session) == 0
    db_session.refresh(we)
    assert we.attempts == 10 and we.processed is False
    assert any("anchor_event_replay_exhausted" in str(e) for e in errors)
    assert _run(db_session) == 0  # exhausted rows are no longer selected
    db_session.refresh(we)
    assert we.attempts == 10


def test_replay_is_oldest_first_and_limited(db_session, fake, monkeypatch):
    _user(db_session)
    monkeypatch.setattr(anchor_tasks, "_REPLAY_LIMIT", 2)
    ids = [fake.add_inbound(DEP, 100000 * (i + 1)) for i in range(3)]
    rows = [_stored(db_session, ids[i], age=1000 - i * 100, n=i) for i in range(3)]
    assert _run(db_session) == 2
    for r in rows:
        db_session.refresh(r)
    assert [r.processed for r in rows] == [True, True, False]


def test_task_is_gated_on_anchor_enabled(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)
    assert anchor_tasks.replay_anchor_events() == 0


def test_beat_schedule_has_replay_every_two_minutes():
    from app.workers.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["replay-anchor-events-every-2min"]
    assert entry["task"] == "app.workers.tasks.anchor_tasks.replay_anchor_events"


def _stored_txn_created(db, txn_id, *, age=300, attempts=0):
    raw = {
        "data": {
            "id": f"ev-{uuid4().hex[:6]}",
            "type": "transaction.created",
            "attributes": {"createdAt": "2026-12-03T14:50:31.2"},
            "relationships": {
                "account": {"data": {"id": DEP, "type": "DepositAccount"}},
                "transaction": {"data": {"id": txn_id, "type": "NIPTransaction"}},
            },
        },
        "included": [],
    }
    we = WebhookEvent(
        provider="anchor",
        provider_event_id=f"anchor:{raw['data']['id']}",
        event_type="transaction.created",
        raw=scrub_anchor_payload(raw),
        processed=False,
        attempts=attempts,
    )
    db.add(we)
    db.commit()
    we.created_at = datetime.now(UTC) - timedelta(seconds=age)
    db.commit()
    return we


def test_replay_sweep_credits_stored_transaction_created(db_session, fake, notified):
    from app.db.models.transaction import Transaction

    user = _user(db_session)
    credited = fake.add_payment(DEP, 10000)
    probes = [fake.add_payment("probe-anc_acc", 10000) for _ in range(3)]
    rows = [_stored_txn_created(db_session, fake.transaction_id_for(credited))]
    rows += [_stored_txn_created(db_session, fake.transaction_id_for(p)) for p in probes]
    assert _run(db_session) == 4
    assert _bal(db_session, user) == Decimal("100.00")
    for r in rows:
        db_session.refresh(r)
        assert r.processed is True
    assert [r.last_error for r in rows] == [None] + ["ignored:unknown_account"] * 3
    assert len(notified) == 1
    assert db_session.query(Transaction).one().meta["credit_source"] == "replay"
    assert _run(db_session) == 0


def test_replay_sweep_retries_unsettled_payment_until_settled(db_session, fake, notified):
    user = _user(db_session)
    pid = fake.add_payment(DEP, 10000, settled=False)
    tid = fake.add_transaction(DEP, 10000, payment_id=pid)
    we = _stored_txn_created(db_session, tid)
    assert _run(db_session) == 0
    db_session.refresh(we)
    assert we.processed is False and we.attempts == 1 and we.last_error == "not_completed"
    fake.settle_payment(pid)
    assert _run(db_session) == 1
    assert _bal(db_session, user) == Decimal("100.00")
