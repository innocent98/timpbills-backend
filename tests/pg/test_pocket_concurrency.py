"""Postgres only: a send and a pocket deposit racing (pockets plan Review Focus 1).

Anchor does not know about pockets, so it cannot refuse a send that would use
pocket money. What stops it is the per user money lock both paths take, and,
behind it, the shortfall rule under the wallet row lock.
"""

from decimal import Decimal

import pytest
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis
from sqlalchemy import select

from app.core.config import settings
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.savings_pocket_entry import SavingsPocketEntry
from app.db.models.wallet import Wallet
from app.services.anchor_money_service import AnchorMoneyService, P2POutcome
from app.services.pocket_service import PocketError, PocketService
from tests.pg.test_concurrency_money import DEP_A, DEP_B, check, count, mk_user, seed_anchor

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _pockets_on(monkeypatch):
    monkeypatch.setattr(settings, "POCKETS_ENABLED", True)


def _seed(pg, fake_anchor):
    s = pg.factory()
    a = mk_user(s, DEP_A, "5500000001", "5000.00")
    b = mk_user(s, DEP_B, "5500000002", "100.00", first="Bola", last="Ade")
    pocket = SavingsPocket(user_id=a, name="Rent", target_amount=Decimal("10000"), colour="green")
    s.add(pocket)
    s.commit()
    pid = pocket.id
    s.close()
    seed_anchor(fake_anchor, dep_acct_a=500_000, dep_acct_b=10_000)
    return a, b, pid


def _jobs(fake_anchor, a, b, pid, redis_for):
    async def send(r):
        redis = redis_for(r)
        svc = AnchorMoneyService(r.session, fake_anchor, redis)
        r.sync()
        return await svc.send_p2p(
            sender_id=a,
            recipient_id=b,
            amount=Decimal("3000.00"),
            narration=None,
            idem_key="pg-pocket-race",
        )

    async def deposit(r):
        redis = redis_for(r)
        money = AnchorMoneyService(r.session, fake_anchor, redis)
        svc = PocketService(r.session, redis, money=money)
        r.sync()
        return await svc.deposit(a, pid, "3000.00", key="pg-dep")

    return send, deposit


def _state(pg, a, pid):
    c = check(pg)
    w = c.execute(select(Wallet).where(Wallet.user_id == a)).scalar_one()
    pocket = c.get(SavingsPocket, pid)
    out = (Decimal(w.balance), Decimal(w.pockets_total), Decimal(pocket.balance))
    shortfalls = count(c, SavingsPocketEntry, SavingsPocketEntry.kind == "shortfall")
    c.close()
    return out, shortfalls


def test_concurrent_send_and_deposit_cannot_overspend(pg, fake_anchor, race):
    """Both racers share one Redis, as production does: the money lock lets one
    in; the other is refused (busy, or not enough once the first is done)."""
    a, b, pid = _seed(pg, fake_anchor)
    server = FakeServer()
    send, deposit = _jobs(
        fake_anchor, a, b, pid, lambda r: FakeRedis(server=server, decode_responses=True)
    )
    s, d = race(send, deposit)

    sent = s.error is None and s.value.outcome is P2POutcome.completed
    saved = d.error is None
    assert not (sent and saved), (s.value, s.error, d.value, d.error)
    assert sent or saved
    if not saved:
        assert isinstance(d.error, PocketError)
        assert d.error.code in ("TX_IN_FLIGHT", "INSUFFICIENT_BALANCE")
    (balance, total, pocket), shortfalls = _state(pg, a, pid)
    assert total == pocket and total <= balance
    assert shortfalls == 0  # the lock, not the backstop, kept them apart
    assert balance == Decimal("2000.00" if sent else "5000.00")


def test_without_the_shared_lock_the_invariant_holds_in_any_order(pg, fake_anchor, race):
    """Private Redis per racer (the lock cannot serialise them): whatever
    interleaving Postgres allows, the pockets never end above the balance.
    This does not force the interleaving where the shortfall rule fires (the
    racers may run one after the other); that rule is proven step by step in
    ``tests/services/test_pocket_service.py`` (the shortfall tests)."""
    a, b, pid = _seed(pg, fake_anchor)
    send, deposit = _jobs(fake_anchor, a, b, pid, lambda r: r.redis)
    race(send, deposit)
    (balance, total, pocket), _shortfalls = _state(pg, a, pid)
    assert total == pocket
    assert total <= balance
    assert balance >= Decimal("2000.00")
