"""reconcile_anchor_balances: batch behaviour and flag gating."""

from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from app.core.config import settings
from app.db.models._enums import WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.anchor.errors import AnchorUnavailable
from app.integrations.anchor.fake import FakeAnchorClient
from app.workers.tasks import anchor_tasks

NOW = datetime(2026, 12, 3, 10, 30, tzinfo=UTC)


def _acct(db, dep, provider=WalletProvider.anchor):
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+234{uuid4().int % 10**10:010d}",
        full_name="Ada Obi",
        password_hash="x",
    )
    db.add(u)
    db.commit()
    db.add(AnchorAccount(user_id=u.id, status=AnchorAccountStatus.active, deposit_account_id=dep))
    db.add(
        Wallet(
            user_id=u.id, balance=Decimal("0.00"), balance_cap=Decimal("1000"), provider=provider
        )
    )
    db.commit()


def _scope(db):
    @contextmanager
    def scope():
        yield db

    return scope


async def test_anchor_unavailable_skips_account_not_batch(db_session):
    _acct(db_session, "dep-a")
    _acct(db_session, "dep-b")
    _acct(db_session, "dep-paystack", provider=WalletProvider.paystack)
    fake = FakeAnchorClient()
    original = fake.get_balance

    async def flaky(account_id):
        if account_id == "dep-a":
            raise AnchorUnavailable(503, "HTTP 503")
        return await original(account_id)

    fake.get_balance = flaky
    counts = await anchor_tasks.reconcile_anchor_balances_impl(
        _scope(db_session), fake, lambda: NOW
    )
    assert counts["failed"] == 1
    assert counts["matched"] == 1  # the other account still reconciled
    # the paystack-provider account is also picked now (backstop only)
    assert counts["backstop_only"] == 1
    assert sum(counts.values()) == 3


async def test_reconcile_closes_shared_http_client(monkeypatch):
    calls = []

    async def fake_shutdown():
        calls.append("closed")

    async def ok(scope, client):
        return {}

    monkeypatch.setattr(anchor_tasks, "shutdown_http", fake_shutdown)
    monkeypatch.setattr(anchor_tasks, "reconcile_anchor_balances_impl", ok)
    await anchor_tasks._reconcile_then_close(None, None)
    assert calls == ["closed"]


def test_reconcile_task_skips_when_flag_off(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)

    def boom(*a, **kw):
        raise AssertionError("must not touch DB or Anchor")

    monkeypatch.setattr(anchor_tasks, "SessionLocal", boom)
    assert anchor_tasks.reconcile_anchor_balances() == {}


async def test_master_alert_fires_even_when_account_loop_runs_past_minute_5(db_session):
    from datetime import timedelta

    from loguru import logger

    _acct(db_session, "dep-a")
    fake = FakeAnchorClient()
    fake.add_org_account("master-1", "MASTER")
    fake.set_balance("master-1", 1_000_000)  # 10,000 naira, below the default
    clock = {"t": datetime(2026, 12, 3, 10, 3, tzinfo=UTC)}

    original = fake.get_balance

    async def slow_get_balance(account_id):
        clock["t"] += timedelta(minutes=4)  # every account call burns 4 minutes
        return await original(account_id)

    fake.get_balance = slow_get_balance
    errors: list[str] = []
    sink = logger.add(
        lambda m: errors.append(m.record["message"]) if m.record["level"].name == "ERROR" else None
    )
    try:
        await anchor_tasks.reconcile_anchor_balances_impl(
            _scope(db_session), fake, lambda: clock["t"]
        )
    finally:
        logger.remove(sink)
    assert errors == ["anchor_master_low available_naira=10000"]
    assert clock["t"].minute >= 5  # the loop really did run past the window


async def test_paystack_provider_account_missed_inbound_credited_no_drift(db_session):
    from app.db.models.anchor_balance_drift import AnchorBalanceDrift
    from app.db.models.transaction import Transaction

    _acct(db_session, "dep-ps", provider=WalletProvider.paystack)
    fake = FakeAnchorClient()
    fake.add_inbound("dep-ps", 100_000)
    counts = await anchor_tasks.reconcile_anchor_balances_impl(
        _scope(db_session), fake, lambda: NOW
    )
    assert counts["backstop_only"] == 1
    db_session.expire_all()
    assert db_session.query(Wallet).one().balance == Decimal("1000.00")
    assert db_session.query(Transaction).count() == 1
    assert db_session.query(AnchorBalanceDrift).count() == 0
