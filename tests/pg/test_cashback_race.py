"""Cashback accrual under real row locks (Earn C2).

``CashbackService.accrue`` takes the wallet row lock before it reads the caps
and writes the earnings row. SQLite ignores ``FOR UPDATE``, so only Postgres
proves that two concurrent accruals for one user neither pay a bill twice nor
pass the daily cap together.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func

from app.core.config import settings
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.earning import CashbackRule, Earning
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.services.cashback_service import CashbackService
from app.services.transaction_service import TransactionService

D = Decimal


@pytest.fixture(autouse=True)
def _cashback_on(monkeypatch):
    monkeypatch.setattr(settings, "CASHBACK_ENABLED", True)


def _seed(pg, bills: int) -> list:
    """One user, the airtime rule (2%, ₦200 a day), and ``bills`` successful
    ₦10,000 airtime bills, each worth ₦200 on its own (commission ₦700)."""
    s = pg.factory()
    s.add(
        CashbackRule(
            service_key="airtime",
            mode="percent",
            rate=D("2"),
            min_amount=D("0"),
            cap_group="airtime_data",
            daily_cap=D("200"),
            monthly_cap=None,
            max_commission_share=D("0.5"),
            enabled=True,
        )
    )
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Cashback Racer",
        password_hash="x",
        kyc_level=KycLevel.tier_2,
    )
    s.add(u)
    s.commit()
    s.add(Wallet(user_id=u.id, balance=D("0"), balance_cap=D("5000000")))
    s.commit()
    svc = TransactionService(db=s)
    ids = []
    for _ in range(bills):
        tx = svc.create(
            user_id=u.id,
            type=TransactionType.airtime,
            amount=D("10000"),
            meta={"service_id": "mtn", "provider_commission": {"computed_amount": "700"}},
        )
        svc.transition(tx, to_status=TransactionStatus.processing, reason="t")
        svc.transition(tx, to_status=TransactionStatus.success, reason="t")
        ids.append(tx.id)
    s.commit()
    s.close()
    return ids


def _accrue(tx_id):
    async def job(r):
        tx = r.session.get(Transaction, tx_id)
        r.sync()
        row = CashbackService(r.session).accrue(tx)
        return None if row is None else row.amount

    return job


def _paid(pg) -> list[Decimal]:
    s = pg.factory()
    return [
        a for (a,) in s.query(Earning.amount).filter(Earning.amount > 0).order_by(Earning.amount)
    ]


def test_the_same_bill_accrued_twice_at_once_pays_once(pg, race):
    (bill,) = _seed(pg, 1)
    out = race(_accrue(bill), _accrue(bill))
    assert [o.error for o in out] == [None, None]
    assert _paid(pg) == [D("200.00")]
    s = pg.factory()
    assert s.query(func.count(Earning.id)).scalar() == 1


def test_two_bills_at_once_never_pass_the_daily_cap_together(pg, race):
    a, b = _seed(pg, 2)
    out = race(_accrue(a), _accrue(b))
    assert [o.error for o in out] == [None, None]
    # One bill takes the whole ₦200 day; the other earns nothing.
    assert _paid(pg) == [D("200.00")]
    assert sorted(str(o.value) for o in out) == ["200.00", "None"]
