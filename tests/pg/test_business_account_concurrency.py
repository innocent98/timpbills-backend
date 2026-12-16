"""Postgres only: the business account opening claim and the ledger row lock (Task B7).

SQLite has no ``FOR UPDATE`` and no real concurrent ``UPDATE ... RETURNING``,
so the two things that keep business money right under load are proven here:
two workers opening the same account open ONE at Anchor, and two credits (or
a credit and its replay) landing together leave balance == sum(ledger).
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.db.models.business import Business
from app.db.models.business_account import BusinessAccount
from app.db.models.business_ledger_entry import BusinessLedgerEntry
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.integrations.anchor.fake_business import FakeAnchorBusinessClient
from app.services.business_account_service import BusinessAccountService, credit
from tests.business._factories import install_pii_keys, make_business, make_user


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    install_pii_keys(monkeypatch)


class _ThreadSafeFake(FakeAnchorBusinessClient):
    def __init__(self) -> None:
        super().__init__()
        self._mutex = threading.Lock()

    async def create_current_account(self, customer_id):
        with self._mutex:
            return await super().create_current_account(customer_id)

    async def list_customer_deposit_accounts(self, customer_id):
        # Slow on purpose: without the claim, both racers would list "none"
        # here and both create. The claim is what stops the second one.
        seen = await super().list_customer_deposit_accounts(customer_id)
        time.sleep(0.3)
        return seen


def _verified(s, fake) -> Business:
    cid = f"anc_bcst_{uuid.uuid4().hex[:8]}"
    fake._save(cid, {"status": "approved", "accounts": [], "officers": {}, "documents": {}})
    b = make_business(s, make_user(s), status="verified", anchor_customer_id=cid)
    b.verified_at = datetime.now(UTC)
    s.commit()
    return b


def test_two_opens_make_one_account(pg, race):
    fake = _ThreadSafeFake()
    s = pg.factory()
    bid = _verified(s, fake).id  # plain id: an expired ORM row would refresh on `s`

    def job():
        async def run(r):
            r.sync()
            return await BusinessAccountService(r.session, fake).open_account(bid)

        return run

    outcomes = race(job(), job())
    assert [o.error for o in outcomes] == [None, None]
    assert [c[0] for c in fake.calls].count("create_current_account") == 1
    s.expire_all()
    assert s.execute(select(func.count(BusinessAccount.id))).scalar_one() == 1
    assert s.get(Business, bid).status == "active"
    # One racer opened it; the other found the claim taken and did nothing.
    assert sorted(o.value is None for o in outcomes) == [False, True]


def _account(s, fake) -> uuid.UUID:
    b = _verified(s, fake)
    acct = BusinessAccount(
        business_id=b.id,
        anchor_deposit_account_id=f"dep-{b.id.hex[:8]}",
        account_number_masked="******0001",
    )
    s.add(acct)
    s.commit()
    return acct.id


def _paying_tx(s, amount: Decimal) -> uuid.UUID:
    """The payer's own transaction row (the ledger FK points at it)."""
    tx = Transaction(
        user_id=make_user(s).id,
        reference=f"P2P-{uuid.uuid4().hex[:12]}",
        type=TransactionType.p2p_sent,
        status=TransactionStatus.success,
        amount=amount,
    )
    s.add(tx)
    s.commit()
    return tx.id


def _credit_job(account_id, tx_id, amount):
    async def run(r):
        r.sync()
        entry = credit(
            r.session,
            account_id=account_id,
            amount=amount,
            source="merchant_qr",
            payer_user_id=None,
            payer_transaction_id=tx_id,
        )
        r.session.commit()
        return entry.id

    return run


def test_concurrent_credits_keep_balance_equal_to_ledger(pg, race):
    s = pg.factory()
    acct = _account(s, FakeAnchorBusinessClient())
    outcomes = race(
        _credit_job(acct, _paying_tx(s, Decimal("700.00")), Decimal("700.00")),
        _credit_job(acct, _paying_tx(s, Decimal("300.25")), Decimal("300.25")),
    )
    assert [o.error for o in outcomes] == [None, None]
    s.expire_all()
    total = s.execute(
        select(func.sum(BusinessLedgerEntry.amount)).where(
            BusinessLedgerEntry.business_account_id == acct
        )
    ).scalar_one()
    assert s.get(BusinessAccount, acct).balance == Decimal("1000.25") == total


def test_concurrent_replay_credits_once(pg, race):
    s = pg.factory()
    acct = _account(s, FakeAnchorBusinessClient())
    tx = _paying_tx(s, Decimal("450.00"))
    outcomes = race(
        _credit_job(acct, tx, Decimal("450.00")),
        _credit_job(acct, tx, Decimal("450.00")),
    )
    assert [o.error for o in outcomes] == [None, None]
    assert outcomes[0].value == outcomes[1].value
    s.expire_all()
    assert s.get(BusinessAccount, acct).balance == Decimal("450.00")
    assert s.execute(select(func.count(BusinessLedgerEntry.id))).scalar_one() == 1
