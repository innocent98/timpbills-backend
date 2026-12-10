"""Savings pockets plan Task P4 (Review Focus 5): pocket moves are internal.

No money enters or leaves the account when it moves into or out of a pocket,
so statements, spend summaries, transfer reports and admin money totals leave
those rows out, facts mark them ``internal``, and account deletion closes the
(empty) pockets. History shows them; see ``tests/api/test_pockets.py`` for the
labels.
"""
# ruff: noqa: F811  (pytest fixtures imported from the P2P test module)

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.core.config import settings
from app.core.security import hash_password
from app.db.models._enums import (
    POCKET_TX_TYPES,
    PocketStatus,
    TransactionType,
    TransferReportReason,
)
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.transaction import Transaction
from app.db.models.transaction_fact import TransactionFact
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services import account_deletion_service as deletion_mod
from app.services.account_deletion_service import AccountDeletionService
from app.services.admin_service import AdminService
from app.services.pocket_service import PocketService, history_label
from app.services.spend_summary_service import SpendSummaryService
from app.services.statement_service import StatementService
from app.services.transaction_service import TransactionService
from app.services.transfer_report_service import ReportTargetNotFound, TransferReportService
from tests.services.test_anchor_money_service_p2p import (  # noqa: F401 (fixtures)
    _enabled,
    env,
    notified,
)

LAGOS = ZoneInfo("Africa/Lagos")


@pytest.fixture(autouse=True)
def _pockets_on(monkeypatch):
    monkeypatch.setattr(settings, "POCKETS_ENABLED", True)


async def _saved(env):
    """One deposit of 1,000 and one move back of 400 for ``env.a``, plus one
    ordinary purchase of 100 so each check has a real row to keep."""
    svc = PocketService(env.db, env.redis, money=env.svc)
    p = svc.create(env.a, name="Rent", target_amount="10000", colour="green")
    dep = await svc.deposit(env.a, p.id, "1000", key="d1")
    wd = await svc.withdraw(env.a, p.id, "400", key="w1")
    buy = TransactionService(db=env.db).create(
        user_id=env.a, type=TransactionType.gift_card, amount=Decimal("100.00"), meta={}
    )
    return p, dep.transaction, wd.transaction, buy


def _today():
    return datetime.now(UTC).astimezone(LAGOS).date()


async def test_statement_excludes_pocket_rows(env):
    _p, dep, wd, buy = await _saved(env)
    svc = StatementService(env.db)
    refs = {row.reference for row, _tx in svc.rows(env.a, _today() - timedelta(days=1), _today())}
    assert buy.reference in refs
    assert dep.reference not in refs and wd.reference not in refs


async def test_statement_months_ignore_a_user_with_only_pocket_rows(env):
    svc = PocketService(env.db, env.redis, money=env.svc)
    p = svc.create(env.a, name="Rent", target_amount="10000", colour="green")
    await svc.deposit(env.a, p.id, "1000", key="d1")
    assert StatementService(env.db).months(env.a) == []


async def test_spent_this_week_excludes_pocket_rows(env):
    await _saved(env)
    today = _today()
    data = SpendSummaryService(env.db).summarise(env.a, today - timedelta(days=6), today)
    assert data["money_out"] == "100.00"
    assert data["money_in"] == "0.00"


async def test_report_issue_refused_on_pocket_row(env):
    _p, dep, wd, _buy = await _saved(env)
    user = env.db.get(User, env.a)
    for tx in (dep, wd):
        with pytest.raises(ReportTargetNotFound):
            TransferReportService(env.db).report_transaction(
                user, tx.reference, list(TransferReportReason)[0], None
            )


async def test_facts_row_internal_direction(env):
    p, dep, wd, _buy = await _saved(env)
    for tx in (dep, wd):
        fact = env.db.get(TransactionFact, tx.id)
        assert (fact.direction, fact.counterparty_key) == ("internal", f"pocket:{p.id}")


async def test_admin_dashboard_totals_leave_out_pocket_rows(env):
    svc = AdminService(db=env.db)
    start, end = datetime.now(UTC) - timedelta(hours=1), datetime.now(UTC) + timedelta(hours=1)
    before = svc._window_metrics(start, end)
    pocket = PocketService(env.db, env.redis, money=env.svc)
    p = pocket.create(env.a, name="Rent", target_amount="10000", colour="green")
    await pocket.deposit(env.a, p.id, "1000", key="d1")
    await pocket.withdraw(env.a, p.id, key="w1")
    after = svc._window_metrics(start, end)
    assert after == before
    assert env.db.query(Transaction).filter(Transaction.type.in_(POCKET_TX_TYPES)).count() == 2


def test_history_label_copy():
    meta = {"pocket_name": "School fees"}
    assert history_label(TransactionType.pocket_deposit, meta) == "Saved to School fees"
    assert history_label(TransactionType.pocket_withdrawal, meta) == "Moved from School fees"
    assert history_label(TransactionType.pocket_withdrawal, {}) == "Moved from your pocket"
    assert history_label(TransactionType.gift_card, meta) is None
    for t in POCKET_TX_TYPES:
        label = history_label(t, meta)
        assert "-" not in label and "interest" not in label.lower()


class _Store:
    async def revoke_all(self, *, user_id):
        return None


async def test_deletion_closes_empty_pockets(db_session, monkeypatch):
    monkeypatch.setattr(deletion_mod, "dispatch_delay", lambda **kw: None)
    u = User(
        id=uuid.uuid4(),
        email="pockets.delete@example.com",
        phone="+2348000000777",
        full_name="P",
        password_hash=hash_password("Secret123"),
        is_active=True,
    )
    db_session.add(u)
    db_session.flush()
    db_session.add(Wallet(user_id=u.id, balance=Decimal("0.00"), balance_cap=Decimal("50000.00")))
    pockets = [
        SavingsPocket(
            user_id=u.id,
            name=name,
            target_amount=Decimal("5000.00"),
            colour="green",
            balance=Decimal("0.00"),
            status=PocketStatus.open.value,
        )
        for name in ("Rent", "Phone")
    ]
    db_session.add_all(pockets)
    db_session.commit()
    await AccountDeletionService(db=db_session, token_store=_Store()).request_deletion(user=u)
    db_session.expire_all()
    for p in pockets:
        row = db_session.get(SavingsPocket, p.id)
        assert row.status == PocketStatus.closed.value and row.closed_at is not None
