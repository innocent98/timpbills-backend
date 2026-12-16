"""settle_anchor_book_transfers: the outbox backstop (L8)."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.config import settings
from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.integrations.anchor.fake import FakeAnchorClient
from app.services.anchor_money_service import book_reference
from app.services.transaction_service import TransactionService
from app.workers.tasks import anchor_tasks

DEP = "dep-acct-0001"
MASTER = "master-acct-0001"


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)


@pytest.fixture
def errors():
    from loguru import logger as log

    seen: list[str] = []
    hid = log.add(lambda m: seen.append(str(m)), level="ERROR")
    yield seen
    log.remove(hid)


@pytest.fixture
def env(db_session, fake_redis):
    db = db_session
    user = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Obi",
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
    db.add(
        Wallet(
            user_id=user.id,
            balance=Decimal("5000.00"),
            balance_cap=Decimal("300000.00"),
            provider=WalletProvider.anchor,
        )
    )
    db.commit()
    fake = FakeAnchorClient()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(MASTER, 10_000_000)
    fake.set_balance(DEP, 500_000)
    clock = {"now": datetime.now(UTC)}

    @contextmanager
    def scope():
        yield db

    return type(
        "Env",
        (),
        {"db": db, "user": user, "fake": fake, "redis": fake_redis, "clock": clock, "scope": scope},
    )


def _row(env, *, age_s=120, next_at=None, amount="1000.00", status=BookStatus.queued):
    svc = TransactionService(db=env.db)
    original = svc.create(user_id=env.user.id, type=TransactionType.airtime, amount=Decimal(amount))
    svc.transition(original, to_status=TransactionStatus.failed, reason="t")
    refund, _ = svc.create_refund(
        original_tx=original,
        amount=Decimal(amount),
        reason="t",
        status=TransactionStatus.processing,
    )
    row = AnchorBookTransfer(
        user_id=env.user.id,
        transaction_id=refund.id,
        direction=BookDirection.credit,
        purpose=BookPurpose.refund,
        status=status,
        amount_kobo=100_000,
        base_reference=book_reference(refund.reference, BookDirection.credit),
        last_attempt=0,
        next_attempt_at=next_at,
    )
    env.db.add(row)
    env.db.commit()
    row.created_at = datetime.now(UTC) - timedelta(seconds=age_s)
    env.db.commit()
    return row.id


async def _sweep(env):
    return await anchor_tasks.settle_anchor_book_transfers_impl(
        env.scope, env.fake, env.redis, lambda: env.clock["now"]
    )


def _status(env, rid):
    env.db.expire_all()
    return env.db.get(AnchorBookTransfer, rid).status


async def test_sweep_settles_due_rows_and_skips_the_rest(env):
    now = env.clock["now"]
    old_null = _row(env, age_s=120)
    young_null = _row(env, age_s=5)
    due = _row(env, next_at=now - timedelta(seconds=1), status=BookStatus.sending)
    not_due = _row(env, next_at=now + timedelta(minutes=5))
    done = _row(env, status=BookStatus.completed)
    assert await _sweep(env) == 2
    assert _status(env, old_null) == BookStatus.completed
    assert _status(env, due) == BookStatus.completed
    assert _status(env, young_null) == BookStatus.queued
    assert _status(env, not_due) == BookStatus.queued
    assert _status(env, done) == BookStatus.completed


async def test_sweep_is_oldest_first_and_limited(env, monkeypatch):
    monkeypatch.setattr(anchor_tasks, "_BOOK_SWEEP_LIMIT", 2)
    newest = _row(env, age_s=100)
    oldest = _row(env, age_s=900)
    middle = _row(env, age_s=500)
    assert await _sweep(env) == 2
    assert _status(env, oldest) == BookStatus.completed
    assert _status(env, middle) == BookStatus.completed
    assert _status(env, newest) == BookStatus.queued


async def test_sweep_backoff_and_alert_once_per_hour(env, errors):
    env.fake.set_balance(MASTER, 0)  # every attempt fails: INSUFFICIENT_BALANCE
    rid = _row(env)
    alerts = []
    for _ in range(7):
        env.clock["now"] += timedelta(minutes=16)
        errors.clear()
        await _sweep(env)
        alerts.append(any("anchor_book_credit_stuck" in e for e in errors))
    # failures 1-4 silent, the 5th alerts, the 6th and 7th (16 min later) are quiet
    assert alerts == [False, False, False, False, True, False, False]
    # inside its backoff the sweep does not even touch the row
    errors.clear()
    assert await _sweep(env) == 0
    env.clock["now"] += timedelta(hours=1)
    await _sweep(env)
    assert any("anchor_book_credit_stuck" in e for e in errors)
    assert _status(env, rid) == BookStatus.queued


async def test_paused_outbox_alerts_once_an_hour_with_counts_only(env, errors):
    _row(env)
    _row(env, status=BookStatus.sending)
    _row(env, status=BookStatus.completed)
    n = await anchor_tasks.alert_outbox_paused_impl(env.scope, env.redis)
    assert n == 2
    paused = [e for e in errors if "anchor_outbox_paused" in e]
    assert len(paused) == 1 and "open=2" in paused[0]
    await anchor_tasks.alert_outbox_paused_impl(env.scope, env.redis)  # inside the hour
    assert len([e for e in errors if "anchor_outbox_paused" in e]) == 1


async def test_paused_outbox_silent_when_nothing_is_open(env, errors):
    _row(env, status=BookStatus.completed)
    assert await anchor_tasks.alert_outbox_paused_impl(env.scope, env.redis) == 0
    assert not any("anchor_outbox_paused" in e for e in errors)


def test_sweep_flag_off_runs_the_paused_check_not_the_sweep(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)
    called = []

    async def fake_alert():
        called.append(1)

    monkeypatch.setattr(anchor_tasks, "_alert_outbox_paused_then_close", fake_alert)
    assert anchor_tasks.settle_anchor_book_transfers() == 0
    assert called == [1]


def test_sweep_gated_on_flag(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)

    def boom(*a, **k):
        raise AssertionError("must not run")

    async def no_alert():
        return None

    monkeypatch.setattr(anchor_tasks, "settle_anchor_book_transfers_impl", boom)
    monkeypatch.setattr(anchor_tasks, "_alert_outbox_paused_then_close", no_alert)
    assert anchor_tasks.settle_anchor_book_transfers() == 0


def test_beat_runs_the_sweep_every_minute():
    from celery.schedules import crontab

    from app.workers.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["settle-anchor-book-transfers-every-min"]
    assert entry["task"] == "app.workers.tasks.anchor_tasks.settle_anchor_book_transfers"
    assert entry["schedule"] == crontab(minute="*")


# ── M4: failed purchase debits are looked up again for 24 hours ─────────────


def _failed_debit(env, *, created_ago=timedelta(0)):
    svc = TransactionService(db=env.db)
    tx = svc.create(user_id=env.user.id, type=TransactionType.airtime, amount=Decimal("1000.00"))
    svc.transition(tx, to_status=TransactionStatus.failed, reason="anchor_debit_unconfirmed")
    row = AnchorBookTransfer(
        user_id=env.user.id,
        transaction_id=tx.id,
        direction=BookDirection.debit,
        purpose=BookPurpose.purchase,
        status=BookStatus.failed,
        failure_reason="not_found",
        amount_kobo=100_000,
        base_reference=book_reference(tx.reference, BookDirection.debit),
        last_attempt=1,
    )
    env.db.add(row)
    env.db.commit()
    row.created_at = env.clock["now"] - created_ago
    env.db.commit()
    return row


def _mirror(env):
    env.db.expire_all()
    return env.db.query(Wallet).filter_by(user_id=env.user.id).one().balance


async def test_failed_debit_found_completed_later_is_booked_late_once(env):
    row = _failed_debit(env)
    rid, base = row.id, row.base_reference
    env.clock["now"] += timedelta(minutes=2)
    await _sweep(env)  # absent: nothing happens, next look is 10 minutes away
    assert _status(env, rid) == BookStatus.failed
    await env.fake.create_book_transfer(
        source_account_id=DEP,
        destination_account_id=MASTER,
        amount_kobo=100_000,
        reference=f"{base}-a1",
        reason="x",
    )
    env.clock["now"] += timedelta(minutes=5)
    await _sweep(env)  # still inside the 10 minute cadence
    assert _status(env, rid) == BookStatus.failed
    env.clock["now"] += timedelta(minutes=6)
    await _sweep(env)
    assert _status(env, rid) == BookStatus.late_completed
    assert _mirror(env) == Decimal("4000.00")
    refunds = env.db.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).all()
    assert len(refunds) == 1
    env.clock["now"] += timedelta(minutes=30)
    await _sweep(env)  # the refund row is settled; the debit is never looked up again
    assert _mirror(env) == Decimal("5000.00") - Decimal("1000.00") + Decimal("1000.00")


async def test_failed_debit_not_looked_up_after_24_hours(env):
    row = _failed_debit(env, created_ago=timedelta(hours=25))
    rid, base = row.id, row.base_reference
    await env.fake.create_book_transfer(
        source_account_id=DEP,
        destination_account_id=MASTER,
        amount_kobo=100_000,
        reference=f"{base}-a1",
        reason="x",
    )
    await _sweep(env)
    assert _status(env, rid) == BookStatus.failed
    assert _mirror(env) == Decimal("5000.00")


async def test_failed_debit_revisit_ignores_wrong_parties(env, errors):
    row = _failed_debit(env)
    rid, base = row.id, row.base_reference
    await env.fake.create_book_transfer(  # Master -> user under our reference
        source_account_id=MASTER,
        destination_account_id=DEP,
        amount_kobo=100_000,
        reference=f"{base}-a1",
        reason="x",
    )
    await _sweep(env)
    assert _status(env, rid) == BookStatus.failed
    assert _mirror(env) == Decimal("5000.00")
    assert env.db.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).count() == 0
    assert any("anchor_book_unmatched" in e for e in errors)


async def test_sweep_handles_transfer_rows_lookup_only(env):
    """P2P rows are looked up, never created, by the sweep (L11d)."""
    from app.db.models._enums import TransactionType

    other = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Bola Ade",
        password_hash="x",
        kyc_level=KycLevel.tier_2,
    )
    env.db.add(other)
    env.db.commit()
    tx = TransactionService(db=env.db).create(
        user_id=env.user.id, type=TransactionType.p2p_sent, amount=Decimal("100.00")
    )
    row = AnchorBookTransfer(
        user_id=env.user.id,
        counterparty_user_id=other.id,
        transaction_id=tx.id,
        direction=BookDirection.transfer,
        purpose=BookPurpose.p2p,
        status=BookStatus.sending,
        amount_kobo=10_000,
        base_reference=book_reference(tx.reference, BookDirection.transfer),
        last_attempt=1,
    )
    env.db.add(row)
    env.db.commit()
    row.created_at = datetime.now(UTC) - timedelta(seconds=300)
    env.db.commit()
    creates: list[dict] = []
    orig = env.fake.create_book_transfer

    async def spy(**k):
        creates.append(k)
        return await orig(**k)

    env.fake.create_book_transfer = spy
    assert await _sweep(env) >= 1
    assert creates == []
    # absent at Anchor after the grace window: the sender tx failed, nothing sent
    assert _status(env, row.id) == BookStatus.failed
