"""Nightly savings pockets ledger check (plan Task P5)."""
# ruff: noqa: F811  (pytest fixtures imported from the P2P test module)

from decimal import Decimal

import pytest

from app.core.config import settings
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.wallet import Wallet
from app.services.pocket_ledger_check import find_mismatches
from app.services.pocket_service import PocketService
from tests.services.test_anchor_money_service_p2p import (  # noqa: F401 (fixtures)
    _enabled,
    env,
    notified,
)


@pytest.fixture(autouse=True)
def _pockets_on(monkeypatch):
    monkeypatch.setattr(settings, "POCKETS_ENABLED", True)


async def _moves(env):
    """Every entry kind: deposit, part move back, a deleted pocket with money,
    and a shortfall after a debit we could not refuse."""
    svc = PocketService(env.db, env.redis, money=env.svc)
    rent = svc.create(env.a, name="Secret Rent", target_amount="10000", colour="green")
    phone = svc.create(env.a, name="Secret Phone", target_amount="10000", colour="pink")
    await svc.deposit(env.a, rent.id, "2000", key="d1")
    await svc.deposit(env.a, phone.id, "1000", key="d2")
    await svc.withdraw(env.a, rent.id, "500", key="w1")
    await svc.close(env.a, phone.id)
    from app.services.wallet_service import ForcedDebit, WalletService

    WalletService(db=env.db).debit(
        user_id=env.a, amount=Decimal("4000.00"), forced=ForcedDebit.anchor_mirror
    )  # gap 500
    return rent


async def test_consistent_ledger_has_no_mismatch(env):
    rent = await _moves(env)
    env.db.expire_all()
    w = env.db.query(Wallet).filter_by(user_id=env.a).one()
    assert (w.balance, w.pockets_total) == (Decimal("1000.00"), Decimal("1000.00"))
    assert env.db.get(SavingsPocket, rent.id).balance == Decimal("1000.00")
    assert find_mismatches(env.db) == []


async def drift(env):
    """A drifted total (above the pockets and above the balance) and a pocket
    balance its entries do not explain."""
    rent = await _moves(env)
    env.db.query(Wallet).filter_by(user_id=env.a).update({"pockets_total": Decimal("1200.00")})
    env.db.query(SavingsPocket).filter_by(id=rent.id).update({"balance": Decimal("900.00")})
    env.db.commit()
    return rent


async def test_mismatches_found_with_amounts(env):
    rent = await drift(env)
    by_kind = {m.kind: m for m in find_mismatches(env.db)}
    assert set(by_kind) == {"total", "above_balance", "entries"}
    assert by_kind["entries"].pocket_id == rent.id and by_kind["total"].pocket_id is None
    assert (by_kind["total"].expected_kobo, by_kind["total"].actual_kobo) == (90_000, 120_000)
    assert (by_kind["entries"].expected_kobo, by_kind["entries"].actual_kobo) == (100_000, 90_000)
    assert by_kind["above_balance"].expected_kobo == 100_000


def test_no_pockets_no_rows(env):
    assert find_mismatches(env.db) == []
