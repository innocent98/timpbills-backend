"""Postgres only: the free lock under real row locks (approved 2026-12-15).

Two sessions, two threads. Each racer has its own private Redis, so the per user
money lock cannot serialise them: what keeps a break, a withdrawal, a delete
and a lock apart here is the wallet row then pocket row ``FOR UPDATE`` the
service takes, which is the thing under test.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.savings_pocket_entry import SavingsPocketEntry
from app.db.models.wallet import Wallet
from app.services import pocket_lock, pocket_service
from app.services.anchor_money_service import AnchorMoneyService
from app.services.pocket_service import PocketError, PocketService
from tests.pg.test_concurrency_money import DEP_A, check, count, mk_user, seed_anchor

pytestmark = pytest.mark.pg

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
LOCK_DAY = date(2027, 1, 1)
LOCK_OPENS = datetime(2026, 12, 31, 23, 0, tzinfo=UTC)  # 00:00 on 1 January in Lagos


@pytest.fixture(autouse=True)
def _pockets_on(monkeypatch):
    monkeypatch.setattr(settings, "POCKETS_ENABLED", True)


@pytest.fixture
def notices(monkeypatch):
    sent: list[tuple] = []
    monkeypatch.setattr(
        pocket_service, "_send_break_notice", lambda uid, name, ready: sent.append((uid, ready))
    )
    return sent


def _seed(pg, fake_anchor, *, lock_until=LOCK_DAY, break_effective_at=None):
    s = pg.factory()
    a = mk_user(s, DEP_A, "5600000001", "5000.00")
    pocket = SavingsPocket(
        user_id=a,
        name="Rent",
        target_amount=Decimal("10000"),
        colour="green",
        balance=Decimal("3000.00"),
        lock_until=lock_until,
        lock_break_requested_at=None if break_effective_at is None else NOW,
        lock_break_effective_at=break_effective_at,
    )
    s.add(pocket)
    wallet = s.execute(select(Wallet).where(Wallet.user_id == a)).scalar_one()
    wallet.pockets_total = Decimal("3000.00")
    s.commit()
    pid = pocket.id
    s.close()
    seed_anchor(fake_anchor, dep_acct_a=500_000)
    return a, pid


def _svc(r, fake_anchor, now):
    return PocketService(
        r.session,
        r.redis,
        now=lambda: now,
        money=AnchorMoneyService(r.session, fake_anchor, r.redis),
    )


def _state(pg, a, pid):
    c = check(pg)
    w = c.execute(select(Wallet).where(Wallet.user_id == a)).scalar_one()
    pocket = c.get(SavingsPocket, pid)
    out = {
        "pockets_total": Decimal(w.pockets_total),
        "balance": Decimal(pocket.balance),
        "status": pocket.status,
        "requested": pocket.lock_break_requested_at,
        "effective": pocket.lock_break_effective_at,
        "lock_until": pocket.lock_until,
        "withdrawals": count(c, SavingsPocketEntry, SavingsPocketEntry.kind == "withdrawal"),
        "closes": count(c, SavingsPocketEntry, SavingsPocketEntry.kind == "close"),
    }
    c.close()
    return out


def test_break_and_withdraw_race_never_lets_money_out_early(pg, fake_anchor, race, notices):
    a, pid = _seed(pg, fake_anchor)

    async def break_it(r):
        svc = _svc(r, fake_anchor, NOW)
        r.sync()
        return svc.request_break(a, pid)

    async def withdraw(r):
        svc = _svc(r, fake_anchor, NOW)
        r.sync()
        return await svc.withdraw(a, pid, "1000", key="pg-lock-w")

    b, w = race(break_it, withdraw)
    assert b.error is None
    assert isinstance(w.error, PocketError)
    assert w.error.code in ("POCKET_LOCKED", "POCKET_LOCK_BREAKING")
    st = _state(pg, a, pid)
    assert st["balance"] == st["pockets_total"] == Decimal("3000.00")
    assert st["withdrawals"] == 0
    assert st["effective"] is not None


def test_two_breaks_at_once_make_one_break_and_one_notice(pg, fake_anchor, race, notices):
    a, pid = _seed(pg, fake_anchor)

    async def break_it(r):
        svc = _svc(r, fake_anchor, NOW)
        r.sync()
        return svc.request_break(a, pid).lock_break_effective_at

    one, two = race(break_it, break_it)
    assert one.error is None and two.error is None
    assert len(notices) == 1
    st = _state(pg, a, pid)
    assert pocket_lock.aware(st["requested"]) == NOW
    assert pocket_lock.aware(st["effective"]) == NOW + timedelta(hours=48)
    for out in (one, two):
        assert pocket_lock.aware(out.value) == NOW + timedelta(hours=48)


def test_withdraw_and_delete_on_the_lock_day_move_the_money_once(pg, fake_anchor, race, notices):
    a, pid = _seed(pg, fake_anchor)

    async def withdraw_all(r):
        svc = _svc(r, fake_anchor, LOCK_OPENS)
        r.sync()
        return await svc.withdraw(a, pid, None, key="pg-lock-day")

    async def delete(r):
        svc = _svc(r, fake_anchor, LOCK_OPENS)
        r.sync()
        return await svc.close(a, pid)

    w, d = race(withdraw_all, delete)
    st = _state(pg, a, pid)
    assert st["balance"] == st["pockets_total"] == Decimal("0.00")
    assert st["withdrawals"] + st["closes"] <= 1  # one move of ₦3,000, never two
    assert (w.error is None) or (d.error is None)
    if w.error is not None:  # delete went first: the pocket was gone for the withdrawal
        assert w.error.code in ("POCKET_CLOSED",)


def test_the_second_before_the_lock_day_is_still_locked_for_both(pg, fake_anchor, race, notices):
    a, pid = _seed(pg, fake_anchor)
    early = LOCK_OPENS - timedelta(seconds=1)

    async def withdraw(r):
        svc = _svc(r, fake_anchor, early)
        r.sync()
        return await svc.withdraw(a, pid, "1000", key="pg-early")

    async def delete(r):
        svc = _svc(r, fake_anchor, early)
        r.sync()
        return await svc.close(a, pid)

    w, d = race(withdraw, delete)
    assert w.error.code == d.error.code == "POCKET_LOCKED"
    st = _state(pg, a, pid)
    assert st["balance"] == st["pockets_total"] == Decimal("3000.00")
    assert st["status"] == "open"


def test_cancel_and_withdraw_at_the_instant_the_break_finishes(pg, fake_anchor, race, notices):
    """At the exact ready moment the break is over: the cancel is refused (it
    is no longer pending) and the withdrawal goes through. Both orders agree."""
    ready = NOW + timedelta(hours=48)
    a, pid = _seed(pg, fake_anchor, break_effective_at=ready)

    async def cancel(r):
        svc = _svc(r, fake_anchor, ready)
        r.sync()
        return svc.cancel_break(a, pid)

    async def withdraw(r):
        svc = _svc(r, fake_anchor, ready)
        r.sync()
        return await svc.withdraw(a, pid, "1000", key="pg-ready")

    c, w = race(cancel, withdraw)
    assert isinstance(c.error, PocketError) and c.error.code == "POCKET_BREAK_NOT_PENDING"
    assert w.error is None and w.value.moved == Decimal("1000.00")
    st = _state(pg, a, pid)
    assert st["balance"] == st["pockets_total"] == Decimal("2000.00")


def test_cancel_and_withdraw_just_before_the_break_finishes(pg, fake_anchor, race, notices):
    ready = NOW + timedelta(hours=48)
    a, pid = _seed(pg, fake_anchor, break_effective_at=ready)
    early = ready - timedelta(seconds=1)

    async def cancel(r):
        svc = _svc(r, fake_anchor, early)
        r.sync()
        return svc.cancel_break(a, pid)

    async def withdraw(r):
        svc = _svc(r, fake_anchor, early)
        r.sync()
        return await svc.withdraw(a, pid, "1000", key="pg-before")

    c, w = race(cancel, withdraw)
    assert c.error is None
    assert isinstance(w.error, PocketError)
    assert w.error.code in ("POCKET_LOCK_BREAKING", "POCKET_LOCKED")
    st = _state(pg, a, pid)
    assert st["balance"] == Decimal("3000.00") and st["effective"] is None


def test_lock_and_withdraw_race_leaves_a_consistent_pocket(pg, fake_anchor, race, notices):
    """On an unlocked pocket, locking and withdrawing at once: either the money
    moved first and the lock then covers what is left, or the lock won and the
    withdrawal was refused. Never a withdrawal that the lock should have refused
    and never a lock without its date."""
    a, pid = _seed(pg, fake_anchor, lock_until=None)

    async def lock(r):
        svc = _svc(r, fake_anchor, NOW)
        r.sync()
        return svc.set_lock(a, pid, "2027-03-01")

    async def withdraw(r):
        svc = _svc(r, fake_anchor, NOW)
        r.sync()
        return await svc.withdraw(a, pid, "1000", key="pg-lockrace")

    lo, w = race(lock, withdraw)
    assert lo.error is None
    st = _state(pg, a, pid)
    assert st["lock_until"] == date(2027, 3, 1)
    assert st["balance"] == st["pockets_total"]
    if w.error is None:
        assert st["balance"] == Decimal("2000.00") and st["withdrawals"] == 1
    else:
        assert w.error.code == "POCKET_LOCKED"
        assert st["balance"] == Decimal("3000.00") and st["withdrawals"] == 0
