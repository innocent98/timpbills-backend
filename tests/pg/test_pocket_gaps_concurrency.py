"""Postgres only: the pocket gaps under real row locks (2026-12-15).

Shortfall against locks, the break loop limit, and the "ready" push claim. Each
racer has its own session; the wallet row then pocket row ``FOR UPDATE`` (and
``SKIP LOCKED`` in the sweep) is what keeps them apart, which is the thing under
test. The invariant after every race is the nightly ledger check: pockets_total
equals the open pockets, each pocket equals its entries, nothing set aside above
the balance.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.savings_pocket_entry import SavingsPocketEntry
from app.db.models.wallet import Wallet
from app.services import pocket_lock, pocket_lock_sweep, pocket_service
from app.services.anchor_money_service import AnchorMoneyService
from app.services.pocket_ledger_check import find_mismatches
from app.services.pocket_service import PocketError, PocketService
from app.services.wallet_service import ForcedDebit, WalletService
from tests.pg.test_concurrency_money import DEP_A, check, count, mk_user, seed_anchor

pytestmark = pytest.mark.pg

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
LOCK_DAY = date(2027, 1, 1)
LOCK_OPENS = datetime(2026, 12, 31, 23, 0, tzinfo=UTC)  # 00:00 on 1 January in Lagos
FORCED = ForcedDebit.anchor_mirror


@pytest.fixture(autouse=True)
def _pockets_on(monkeypatch):
    monkeypatch.setattr(settings, "POCKETS_ENABLED", True)


@pytest.fixture
def notices(monkeypatch):
    sent: list[tuple] = []
    monkeypatch.setattr(
        pocket_service, "_send_break_notice", lambda uid, name, ready: sent.append((uid, ready))
    )
    monkeypatch.setattr(pocket_service, "_send_shortfall_notice", lambda uid, amount: None)
    monkeypatch.setattr(pocket_service, "_send_shortfall_lock_notice", lambda uid, a, n: None)
    return sent


def _seed(pg, fake_anchor, *, locked="3000.00", free="1000.00", **locked_fields):
    """A user with ₦5,000, a locked pocket and a free pocket (free is older)."""
    s = pg.factory()
    a = mk_user(s, DEP_A, "5600000001", "5000.00")
    free_pocket = SavingsPocket(
        user_id=a,
        name="Free",
        target_amount=Decimal("10000"),
        colour="green",
        balance=Decimal(free),
        created_at=NOW - timedelta(days=10),
    )
    locked_pocket = SavingsPocket(
        user_id=a,
        name="Locked",
        target_amount=Decimal("10000"),
        colour="green",
        balance=Decimal(locked),
        lock_until=LOCK_DAY,
        created_at=NOW,
        **locked_fields,
    )
    s.add_all([free_pocket, locked_pocket])
    s.flush()
    for p in (free_pocket, locked_pocket):  # entries so the ledger check can add up
        s.add(
            SavingsPocketEntry(
                pocket_id=p.id,
                user_id=a,
                kind="deposit",
                amount=p.balance,
                pocket_balance_after=p.balance,
            )
        )
    wallet = s.execute(select(Wallet).where(Wallet.user_id == a)).scalar_one()
    wallet.pockets_total = Decimal(free) + Decimal(locked)
    s.commit()
    ids = (free_pocket.id, locked_pocket.id)
    s.close()
    seed_anchor(fake_anchor, dep_acct_a=500_000)
    return a, ids


def _svc(r, fake_anchor, now):
    return PocketService(
        r.session,
        r.redis,
        now=lambda: now,
        money=AnchorMoneyService(r.session, fake_anchor, r.redis),
    )


def _forced(r, a, naira):
    async def go():
        r.sync()
        WalletService(db=r.session).debit(user_id=a, amount=Decimal(naira), forced=FORCED)
        return True

    return go()


def _view(pg, a, ids):
    c = check(pg)
    w = c.execute(select(Wallet).where(Wallet.user_id == a)).scalar_one()
    free, locked = (c.get(SavingsPocket, i) for i in ids)
    out = {
        "balance": Decimal(w.balance),
        "total": Decimal(w.pockets_total),
        "free": Decimal(free.balance),
        "locked": Decimal(locked.balance),
        "free_status": free.status,
        "lock_until": locked.lock_until,
        "effective": locked.lock_break_effective_at,
        "requested": locked.lock_break_requested_at,
        "next_at": locked.lock_break_next_at,
        "notified": locked.lock_ready_notified_at,
        "shortfalls": count(c, SavingsPocketEntry, SavingsPocketEntry.kind == "shortfall"),
        "mismatches": find_mismatches(c),
    }
    c.close()
    return out


def test_shortfall_and_a_withdrawal_of_the_free_pocket_keep_the_ledger_whole(
    pg, fake_anchor, race, notices
):
    a, ids = _seed(pg, fake_anchor)

    async def shortfall(r):
        return await _forced(r, a, "4500.00")

    async def withdraw(r):
        svc = _svc(r, fake_anchor, NOW)
        r.sync()
        return await svc.withdraw(a, ids[0], None, key="pg-gap-w")

    s, w = race(shortfall, withdraw)
    assert s.error is None
    st = _view(pg, a, ids)
    assert st["mismatches"] == []
    assert st["balance"] == Decimal("500.00")
    assert st["total"] == st["free"] + st["locked"] <= st["balance"]
    # The free pocket is always emptied first, by the withdrawal or the shortfall.
    assert st["free"] == Decimal("0.00")
    assert st["lock_until"] == LOCK_DAY  # the lock stays on what is left
    if w.error is not None:  # the shortfall went first and emptied it
        assert isinstance(w.error, PocketError)
        assert w.error.code == "POCKET_EMPTY"


def test_shortfall_and_a_break_request_agree_in_either_order(pg, fake_anchor, race, notices):
    a, ids = _seed(pg, fake_anchor)

    async def shortfall(r):
        return await _forced(r, a, "4500.00")

    async def break_it(r):
        svc = _svc(r, fake_anchor, NOW)
        r.sync()
        return svc.request_break(a, ids[1])

    s, b = race(shortfall, break_it)
    assert s.error is None and b.error is None
    st = _view(pg, a, ids)
    assert st["mismatches"] == []
    assert st["balance"] == Decimal("500.00")
    assert st["free"] == Decimal("0.00") and st["locked"] == Decimal("500.00")
    assert pocket_lock.aware(st["effective"]) == NOW + timedelta(hours=48)
    assert len(notices) == 1


def test_two_forced_debits_at_once_cover_both_gaps(pg, fake_anchor, race, notices):
    a, ids = _seed(pg, fake_anchor)

    async def debit(r):
        return await _forced(r, a, "2000.00")

    one, two = race(debit, debit)
    assert one.error is None and two.error is None
    st = _view(pg, a, ids)
    assert st["balance"] == Decimal("1000.00")
    assert st["total"] == st["free"] + st["locked"] == Decimal("1000.00")
    assert st["mismatches"] == []
    assert st["free"] == Decimal("0.00") and st["locked"] == Decimal("1000.00")


def test_cancel_and_a_repeat_break_never_start_a_second_break_or_notice(
    pg, fake_anchor, race, notices
):
    """A break is running. Cancel and a repeat request race: cancel first makes
    the repeat a refused request (cooldown); the repeat first is a no-op and the
    cancel then lands. Either way no new break starts and no new notice goes out."""
    a, ids = _seed(
        pg,
        fake_anchor,
        lock_break_requested_at=NOW,
        lock_break_effective_at=NOW + timedelta(hours=48),
    )
    later = NOW + timedelta(hours=1)

    async def cancel(r):
        svc = _svc(r, fake_anchor, later)
        r.sync()
        return svc.cancel_break(a, ids[1])

    async def again(r):
        svc = _svc(r, fake_anchor, later)
        r.sync()
        return svc.request_break(a, ids[1])

    c, b = race(cancel, again)
    assert c.error is None
    if b.error is not None:
        assert isinstance(b.error, PocketError) and b.error.code == "POCKET_BREAK_COOLDOWN"
    st = _view(pg, a, ids)
    assert st["requested"] is None and st["effective"] is None
    assert pocket_lock.aware(st["next_at"]) == NOW + timedelta(hours=24)
    assert notices == []


def test_two_asks_after_a_cancel_are_both_refused(pg, fake_anchor, race, notices):
    a, ids = _seed(pg, fake_anchor, lock_break_next_at=NOW + timedelta(hours=24))
    when = NOW + timedelta(hours=2)

    async def ask(r):
        svc = _svc(r, fake_anchor, when)
        r.sync()
        return svc.request_break(a, ids[1])

    one, two = race(ask, ask)
    for out in (one, two):
        assert isinstance(out.error, PocketError) and out.error.code == "POCKET_BREAK_COOLDOWN"
    assert notices == []
    assert _view(pg, a, ids)["effective"] is None


def test_two_sweeps_at_once_claim_the_ready_push_once(pg, fake_anchor, race, monkeypatch):
    a, ids = _seed(pg, fake_anchor)
    sent: list[tuple] = []
    monkeypatch.setattr(pocket_lock_sweep, "_send", lambda uid, name, reason: sent.append(name))
    now = LOCK_OPENS + timedelta(minutes=5)

    async def sweep(r):
        r.sync()
        return pocket_lock_sweep.sweep_lock_ready(r.session, now=now)

    one, two = race(sweep, sweep)
    assert one.error is None and two.error is None
    assert sent == ["Locked"]
    assert _view(pg, a, ids)["notified"] is not None
    # And a third run, later, finds nothing to do.
    s = pg.factory()
    assert pocket_lock_sweep.sweep_lock_ready(s, now=now + timedelta(minutes=15))["sent"] == 0
    s.close()
    assert sent == ["Locked"]


def test_a_sweep_and_a_relock_never_push_for_the_old_lock_twice(pg, fake_anchor, race, monkeypatch):
    """The lock day has come. The sweep claims it; the customer then locks the
    pocket again and the new lock gets its own push later, once."""
    a, ids = _seed(pg, fake_anchor)
    sent: list[tuple] = []
    monkeypatch.setattr(pocket_lock_sweep, "_send", lambda uid, name, reason: sent.append(reason))
    day = LOCK_OPENS + timedelta(minutes=5)
    s = pg.factory()
    assert pocket_lock_sweep.sweep_lock_ready(s, now=day)["sent"] == 1
    PocketService(s, None, now=lambda: day).set_lock(a, ids[1], "2027-03-01")
    s.close()
    assert _view(pg, a, ids)["notified"] is None
    s = pg.factory()
    later = datetime(2027, 2, 28, 23, 5, tzinfo=UTC)
    assert pocket_lock_sweep.sweep_lock_ready(s, now=later)["sent"] == 1
    assert pocket_lock_sweep.sweep_lock_ready(s, now=later + timedelta(hours=1))["sent"] == 0
    s.close()
    assert sent == ["day", "day"]
