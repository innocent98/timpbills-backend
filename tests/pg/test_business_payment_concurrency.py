"""Postgres only: two payers paying one business at once (Task B8, B10).

The business limits are checked again under a lock on the business account
row, held until the payment row commits. Without it both payers could pass
the daily receive limit together (each saw the other's money not yet there).
"""

from __future__ import annotations

import threading
import time
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.db.models.app_setting import AppSetting
from app.db.models.business_account import BusinessAccount
from app.db.models.business_ledger_entry import BusinessLedgerEntry
from app.db.models.business_payment import BusinessPayment
from app.integrations.anchor.fake_business import FakeAnchorBusinessClient
from app.services import business_payment_service as bps
from app.services.p2p_errors import RecipientCannotReceive
from tests.business._factories import install_pii_keys, make_business, make_user
from tests.pg.test_concurrency_money import DEP_A, DEP_B, check, mk_user, seed_anchor

pytestmark = pytest.mark.pg

BIZ_DEP = "fake-biz-dep-b8"


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    install_pii_keys(monkeypatch)


class _ThreadSafeBusinessFake(FakeAnchorBusinessClient):
    def __init__(self) -> None:
        super().__init__()
        self._mutex = threading.Lock()

    async def create_book_transfer(self, **kw):
        with self._mutex:
            return await super().create_book_transfer(**kw)


def _seed(pg, fake_money, fake_biz):
    s = pg.factory()
    a = mk_user(s, DEP_A, "5500000001", "5000.00")
    b = mk_user(s, DEP_B, "5500000002", "5000.00", first="Bola", last="Ade")
    seed_anchor(fake_money, dep_acct_a=500_000, dep_acct_b=500_000)
    for key, value in (
        ("business_enabled", "true"),
        ("business_qr_enabled", "true"),
        ("business_daily_receive_limit", "1000"),
    ):
        s.add(AppSetting(key=key, value=value))
    biz = make_business(s, make_user(s), status="active")
    acct = BusinessAccount(
        business_id=biz.id, anchor_deposit_account_id=BIZ_DEP, account_number_masked="******0001"
    )
    s.add(acct)
    s.commit()
    fake_biz._store.put(
        f"acc:{BIZ_DEP}", {"frozen": False, "reason": None, "last4": "0001", "balance_kobo": 0}
    )
    ids = (a, b, biz.id, acct.id)
    s.close()
    return ids


def test_two_payers_cannot_pass_the_receive_limit_together(pg, fake_anchor, race, monkeypatch):
    fake_biz = _ThreadSafeBusinessFake()
    a, b, business_id, account_id = _seed(pg, fake_anchor, fake_biz)
    real = bps.BusinessPaymentService._check_receive_limits

    def slow_check(self, payee, amount, balance):
        real(self, payee, amount, balance)
        # Widen the window between "the limit has room" and the commit: the
        # account lock is what makes the second payer wait here.
        time.sleep(0.3)

    monkeypatch.setattr(bps.BusinessPaymentService, "_check_receive_limits", slow_check)

    def job(payer_id):
        async def run(r):
            svc = bps.BusinessPaymentService(
                r.session, transfer_client=fake_biz, money_client=fake_anchor, redis=r.redis
            )
            r.sync()
            return await svc.pay(
                payer_id=payer_id,
                business_id=business_id,
                amount=Decimal("600.00"),
                narration=None,
                idem_key=None,
            )

        return run

    outcomes = race(job(a), job(b))
    errors = [type(o.error) for o in outcomes if o.error is not None]
    assert errors == [RecipientCannotReceive], [o.error for o in outcomes]
    s = check(pg)
    assert s.execute(select(func.count(BusinessPayment.id))).scalar_one() == 1
    total = s.execute(select(func.sum(BusinessLedgerEntry.amount))).scalar_one()
    assert total == Decimal("600.00")
    assert s.get(BusinessAccount, account_id).balance == Decimal("600.00")
