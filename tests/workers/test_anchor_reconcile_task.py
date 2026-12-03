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
    fake.fail_next(503)  # the first Anchor call fails, the rest succeed
    counts = await anchor_tasks.reconcile_anchor_balances_impl(
        _scope(db_session), fake, lambda: NOW
    )
    assert counts["failed"] == 1
    assert counts["matched"] == 1  # the other account still reconciled
    assert sum(counts.values()) == 2  # the paystack wallet was never picked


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
