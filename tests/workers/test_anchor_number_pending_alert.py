"""Alert when an Anchor account waits for its account number for over an hour.

Anchor can accept a deposit account and still not issue its number (seen live on
2026-12-24: account ACTIVE, number list empty). The row sits in ``number_pending``
with no error, so nothing flagged it. The alert logs ERROR ``anchor_number_stuck``
once an hour per row, only after the row has been waiting a full hour."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.core.config import settings
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus as S
from app.db.models.user import User
from app.workers.tasks import anchor_tasks


@pytest.fixture(autouse=True)
def emails(monkeypatch):
    from app.workers.tasks import ops_tasks

    sent: list[dict] = []
    monkeypatch.setattr(ops_tasks.send_ops_email, "delay", lambda **kw: sent.append(kw))
    return sent


@pytest.fixture
def errors():
    from loguru import logger as log

    seen: list[str] = []
    hid = log.add(lambda m: seen.append(str(m)), level="ERROR")
    yield seen
    log.remove(hid)


def _row(db, status=S.number_pending, deposit="dep-0001", **user_kw) -> AnchorAccount:
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+234{uuid4().int % 10**10:010d}",
        full_name="Ada Obi",
        password_hash="x",
        email_verified=True,
        **user_kw,
    )
    db.add(u)
    db.commit()
    a = AnchorAccount(user_id=u.id, status=status, attempts=0, deposit_account_id=deposit)
    db.add(a)
    db.commit()
    return a


@pytest.fixture
def scope(db_session):
    @contextmanager
    def _scope():
        yield db_session

    return _scope


def _stuck(errors):
    return [e for e in errors if "anchor_number_stuck" in e]


async def test_silent_during_the_first_hour(db_session, fake_redis, scope, errors, emails):
    _row(db_session)
    t0 = datetime.now(UTC)
    assert await anchor_tasks.alert_number_pending_impl(scope, fake_redis, now=t0) == 0
    later = t0 + timedelta(minutes=59)
    assert await anchor_tasks.alert_number_pending_impl(scope, fake_redis, now=later) == 0
    assert _stuck(errors) == []
    assert emails == []


async def test_alerts_after_an_hour_once_an_hour_without_personal_data(
    db_session, fake_redis, scope, errors, emails
):
    row = _row(db_session)
    t0 = datetime.now(UTC)
    await anchor_tasks.alert_number_pending_impl(scope, fake_redis, now=t0)
    t1 = t0 + timedelta(minutes=61)
    assert await anchor_tasks.alert_number_pending_impl(scope, fake_redis, now=t1) == 1
    lines = _stuck(errors)
    assert len(lines) == 1
    assert str(row.user_id) in lines[0] and "waiting_minutes=61" in lines[0]
    assert "dep-0001" not in lines[0]  # never the Anchor account id
    # one ops email for the same alert: ids and minutes only
    assert len(emails) == 1
    assert "number" in emails[0]["subject"].lower()
    assert str(row.user_id) in emails[0]["body"] and "61" in emails[0]["body"]
    assert "dep-0001" not in emails[0]["body"] and "@t.co" not in emails[0]["body"]
    # inside the next hour: quiet
    assert (
        await anchor_tasks.alert_number_pending_impl(
            scope, fake_redis, now=t1 + timedelta(minutes=30)
        )
        == 0
    )
    assert len(_stuck(errors)) == 1 and len(emails) == 1
    # an hour later the Redis key has expired (the test clock is fake, so expire it by hand)
    await fake_redis.delete(f"anchor:number_pending_alert:{row.id}")
    assert (
        await anchor_tasks.alert_number_pending_impl(
            scope, fake_redis, now=t1 + timedelta(minutes=61)
        )
        == 1
    )
    assert len(_stuck(errors)) == 2 and len(emails) == 2


async def test_ignores_rows_in_other_states_or_without_a_deposit(
    db_session, fake_redis, scope, errors
):
    _row(db_session, status=S.active)
    _row(db_session, status=S.account_pending, deposit=None)
    _row(db_session, status=S.kyc_pending, deposit=None)
    t0 = datetime.now(UTC)
    await anchor_tasks.alert_number_pending_impl(scope, fake_redis, now=t0)
    assert (
        await anchor_tasks.alert_number_pending_impl(scope, fake_redis, now=t0 + timedelta(hours=3))
        == 0
    )
    assert _stuck(errors) == []


async def test_ignores_closed_users(db_session, fake_redis, scope, errors):
    _row(db_session, deleted_at=datetime.now(UTC))
    t0 = datetime.now(UTC)
    await anchor_tasks.alert_number_pending_impl(scope, fake_redis, now=t0)
    assert (
        await anchor_tasks.alert_number_pending_impl(scope, fake_redis, now=t0 + timedelta(hours=3))
        == 0
    )
    assert _stuck(errors) == []


async def test_a_row_that_got_its_number_stops_alerting(db_session, fake_redis, scope, errors):
    row = _row(db_session)
    t0 = datetime.now(UTC)
    await anchor_tasks.alert_number_pending_impl(scope, fake_redis, now=t0)
    row.status = S.active
    db_session.commit()
    assert (
        await anchor_tasks.alert_number_pending_impl(scope, fake_redis, now=t0 + timedelta(hours=2))
        == 0
    )
    assert _stuck(errors) == []


def test_sweep_task_runs_the_alert_and_survives_its_failure(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    calls: list[str] = []

    async def fake_sweep(db, scope, service_for):
        calls.append("sweep")
        return 0

    async def broken_alert():
        calls.append("alert")
        raise RuntimeError("redis down")

    @contextmanager
    def no_db():
        yield None

    monkeypatch.setattr(anchor_tasks, "_session_scope", no_db)
    monkeypatch.setattr(anchor_tasks, "_sweep_then_close", fake_sweep)
    monkeypatch.setattr(anchor_tasks, "_alert_number_pending_then_close", broken_alert)
    monkeypatch.setattr("app.integrations.anchor.factory.select_anchor_client", lambda: object())
    assert anchor_tasks.sweep_anchor_accounts() == 0
    assert calls == ["sweep", "alert"]


async def test_a_broken_email_queue_does_not_stop_the_alert(
    db_session, fake_redis, scope, errors, monkeypatch
):
    from app.workers.tasks import ops_tasks

    def boom(**kw):
        raise RuntimeError("broker down")

    monkeypatch.setattr(ops_tasks.send_ops_email, "delay", boom)
    _row(db_session)
    t0 = datetime.now(UTC)
    await anchor_tasks.alert_number_pending_impl(scope, fake_redis, now=t0)
    n = await anchor_tasks.alert_number_pending_impl(
        scope, fake_redis, now=t0 + timedelta(minutes=61)
    )
    assert n == 1 and len(_stuck(errors)) == 1
