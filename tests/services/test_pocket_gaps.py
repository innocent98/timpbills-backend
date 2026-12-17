"""Pocket gaps (2026-12-15): the "ready" push sweep, the shortfall rule against
locks, and the break, cancel, break limit.

Same harness as ``test_pocket_lock.py`` (``env.a`` has an Anchor wallet with
₦5,000). No fee, no penalty, no interest anywhere in the copy.
"""
# ruff: noqa: F811  (pytest fixtures imported from the P2P test module)

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.db.models._enums import UserAccessState
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services import pocket_lock, pocket_lock_sweep
from app.services import pocket_service as pocket_mod
from app.services.notification_service import EVENT_CATEGORY, NotificationEvent, _push_copy
from app.services.pocket_service import PocketError, PocketService
from app.services.wallet_service import ForcedDebit, WalletService
from tests.services.test_anchor_money_service_p2p import (  # noqa: F401 (fixtures)
    env,
    logs,
    notified,
)

# 10:00 in Lagos on Tuesday 15 December 2026.
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
LOCK_DAY = date(2027, 1, 1)
LOCK_OPENS = datetime(2026, 12, 31, 23, 0, tzinfo=UTC)  # 00:00 on 1 January in Lagos
FORCED = ForcedDebit.anchor_mirror


@pytest.fixture(autouse=True)
def _pockets_on(monkeypatch):
    monkeypatch.setattr(settings, "POCKETS_ENABLED", True)


@pytest.fixture(autouse=True)
def _clock(env, monkeypatch):
    env.clock["now"] = NOW
    # A forced debit reads the real clock (rightly, in the app). Here it must
    # read the test clock, or lock and break dates expire as real time passes.
    real = pocket_mod.cover_shortfall
    monkeypatch.setattr(
        pocket_mod,
        "cover_shortfall",
        lambda db, wallet, **kw: real(db, wallet, now=env.clock["now"], **kw),
    )


@pytest.fixture
def breaks(monkeypatch):
    sent: list[tuple] = []
    monkeypatch.setattr(
        pocket_mod, "_send_break_notice", lambda uid, name, ready: sent.append((uid, name, ready))
    )
    return sent


@pytest.fixture
def ready_pushes(monkeypatch):
    sent: list[tuple] = []
    monkeypatch.setattr(
        pocket_lock_sweep, "_send", lambda uid, name, reason: sent.append((uid, name, reason))
    )
    return sent


@pytest.fixture
def shortfall_pushes(monkeypatch):
    plain: list[tuple] = []
    lifted: list[tuple] = []
    monkeypatch.setattr(
        pocket_mod, "_send_shortfall_notice", lambda uid, amount: plain.append((uid, amount))
    )
    monkeypatch.setattr(
        pocket_mod,
        "_send_shortfall_lock_notice",
        lambda uid, amount, names: lifted.append((uid, amount, tuple(names))),
    )
    return SimpleNamespace(plain=plain, lifted=lifted)


def _svc(env):
    return PocketService(env.db, env.redis, now=lambda: env.clock["now"], money=env.svc)


def _at(env, moment):
    env.clock["now"] = moment


async def _pocket(env, name="Rent", *, saved="1000", lock_until=LOCK_DAY.isoformat(), age=0):
    """A funded pocket. ``age`` orders creation (bigger is older)."""
    p = _svc(env).create(
        env.a, name=name, target_amount="10000", colour="green", lock_until=lock_until
    )
    env.db.query(SavingsPocket).filter_by(id=p.id).update({"created_at": NOW - timedelta(days=age)})
    env.db.commit()
    if saved:
        await _svc(env).deposit(env.a, p.id, saved, key=f"dep-{p.id}")
    return p


def _row(env, p):
    env.db.expire_all()
    return env.db.get(SavingsPocket, p.id)


def _sweep(env):
    return pocket_lock_sweep.sweep_lock_ready(env.db, now=env.clock["now"])


# ── the ready push ───────────────────────────────────────────────────────────


async def test_lock_day_sends_one_push_and_a_rerun_sends_none(env, ready_pushes):
    p = await _pocket(env)
    _at(env, LOCK_OPENS - timedelta(minutes=1))
    assert _sweep(env)["sent"] == 0 and ready_pushes == []  # still locked
    _at(env, LOCK_OPENS + timedelta(minutes=5))
    assert _sweep(env)["sent"] == 1
    assert ready_pushes == [(env.a, "Rent", "day")]
    assert _row(env, p).lock_ready_notified_at is not None
    _at(env, LOCK_OPENS + timedelta(minutes=20))
    assert _sweep(env)["sent"] == 0
    assert len(ready_pushes) == 1


async def test_a_finished_break_sends_one_push_naming_the_break(env, ready_pushes, breaks):
    p = await _pocket(env)
    _svc(env).request_break(env.a, p.id)
    _at(env, NOW + timedelta(hours=47, minutes=50))
    assert _sweep(env)["sent"] == 0  # still cooling
    _at(env, NOW + timedelta(hours=48, minutes=5))
    assert _sweep(env)["sent"] == 1
    assert ready_pushes == [(env.a, "Rent", "break")]
    _at(env, NOW + timedelta(hours=60))
    assert _sweep(env)["sent"] == 0 and len(ready_pushes) == 1


async def test_a_break_that_ends_with_the_lock_is_one_push_not_two(env, ready_pushes, breaks):
    """Asked 10 hours before the lock day: ready at the lock day, so the break
    and the day are the same moment."""
    p = await _pocket(env, lock_until="2026-12-31")
    _at(env, datetime(2026, 12, 30, 13, 0, tzinfo=UTC))
    _svc(env).request_break(env.a, p.id)
    _at(env, datetime(2026, 12, 30, 23, 20, tzinfo=UTC))
    assert _sweep(env)["sent"] == 1
    _at(env, datetime(2026, 12, 31, 12, 0, tzinfo=UTC))
    assert _sweep(env)["sent"] == 0
    assert [r for _u, _n, r in ready_pushes] == ["break"]
    assert _row(env, p).lock_until == date(2026, 12, 31)


async def test_a_cancelled_break_sends_nothing(env, ready_pushes, breaks):
    p = await _pocket(env)
    _svc(env).request_break(env.a, p.id)
    _svc(env).cancel_break(env.a, p.id)
    _at(env, NOW + timedelta(hours=72))
    assert _sweep(env)["sent"] == 0 and ready_pushes == []


async def test_an_empty_pocket_is_marked_and_not_pushed(env, ready_pushes):
    p = await _pocket(env, saved=None)
    _at(env, LOCK_OPENS + timedelta(minutes=5))
    assert _sweep(env)["sent"] == 0
    assert ready_pushes == []
    assert _row(env, p).lock_ready_notified_at is not None


async def test_an_old_moment_is_marked_and_not_pushed(env, ready_pushes):
    """The first run after this ships, or after the worker was down a day."""
    p = await _pocket(env)
    _at(env, LOCK_OPENS + timedelta(hours=25))
    assert _sweep(env)["sent"] == 0
    assert ready_pushes == []
    assert _row(env, p).lock_ready_notified_at is not None


async def test_a_pocket_without_a_lock_or_with_a_closed_status_is_ignored(env, ready_pushes):
    plain = _svc(env).create(env.a, name="Plain", target_amount="5000", colour="ink")
    gone = await _pocket(env, "Gone", saved=None)
    await _svc(env).close(env.a, gone.id)
    _at(env, LOCK_OPENS + timedelta(minutes=5))
    assert _sweep(env) == {"enabled": True, "sent": 0, "quiet": 0, "skipped": 0}
    assert _row(env, plain).lock_ready_notified_at is None
    assert ready_pushes == []


async def test_nothing_runs_while_the_flag_is_off(env, ready_pushes, monkeypatch):
    p = await _pocket(env)
    monkeypatch.setattr(settings, "POCKETS_ENABLED", False)
    _at(env, LOCK_OPENS + timedelta(minutes=5))
    assert _sweep(env) == {"enabled": False, "sent": 0, "quiet": 0, "skipped": 0}
    assert ready_pushes == []
    assert _row(env, p).lock_ready_notified_at is None


@pytest.mark.parametrize("state", [UserAccessState.suspended, UserAccessState.closed])
async def test_an_account_on_hold_is_marked_quietly(env, ready_pushes, state):
    p = await _pocket(env)
    env.db.query(User).filter_by(id=env.a).update({"access_state": state})
    env.db.commit()
    _at(env, LOCK_OPENS + timedelta(minutes=5))
    assert _sweep(env)["sent"] == 0
    assert ready_pushes == []
    assert _row(env, p).lock_ready_notified_at is not None


async def test_locking_again_earns_a_new_push(env, ready_pushes):
    p = await _pocket(env)
    _at(env, LOCK_OPENS + timedelta(minutes=5))
    assert _sweep(env)["sent"] == 1
    _svc(env).set_lock(env.a, p.id, "2027-03-01")
    assert _row(env, p).lock_ready_notified_at is None
    _at(env, datetime(2027, 2, 28, 23, 5, tzinfo=UTC))  # 00:05 on 1 March in Lagos
    assert _sweep(env)["sent"] == 1
    assert [r for _u, _n, r in ready_pushes] == ["day", "day"]


async def test_a_pocket_another_run_holds_is_skipped_not_doubled(env, ready_pushes, monkeypatch):
    """Two sweeps on one pocket: the second finds it already claimed."""
    p = await _pocket(env)
    _at(env, LOCK_OPENS + timedelta(minutes=5))
    now = env.clock["now"]
    assert pocket_lock_sweep._claim(env.db, p.id, now) == (env.a, "Rent", "day")
    assert pocket_lock_sweep._claim(env.db, p.id, now) is pocket_lock_sweep._SKIPPED


def test_ready_copy_is_plain_and_follows_the_security_free_category():
    break_copy = _push_copy(
        NotificationEvent.pocket_lock_ready, {"name": "Rent", "reason": "break"}
    )
    day_copy = _push_copy(NotificationEvent.pocket_lock_ready, {"name": "Rent", "reason": "day"})
    lifted = _push_copy(
        NotificationEvent.pocket_shortfall_lock_lifted, {"amount": "700", "names": "Rent and Car"}
    )
    assert break_copy.title == "Your pocket is ready"
    assert day_copy.title == "Your lock has ended"
    assert "Rent" in break_copy.body and "Rent" in day_copy.body
    assert "Rent and Car" in lifted.body and "lifted" in lifted.body
    for copy in (break_copy, day_copy, lifted):
        text = (copy.title + " " + copy.body).lower()
        for bad in ("-", "–", "—", "interest", "penalty", "fee ", "earn", "review", "hold"):
            assert bad not in text, (bad, text)
    # Preferences apply: a transaction alert, which the customer can switch off.
    assert EVENT_CATEGORY[NotificationEvent.pocket_lock_ready].value == "transaction_alerts"
    assert EVENT_CATEGORY[NotificationEvent.pocket_shortfall_lock_lifted].value == (
        "transaction_alerts"
    )


# ── the shortfall rule against locks ─────────────────────────────────────────


def _force(env, naira):
    WalletService(db=env.db).debit(user_id=env.a, amount=Decimal(naira), forced=FORCED)
    env.db.expire_all()


def _bal(env, p):
    return Decimal(_row(env, p).balance)


async def test_unlocked_pockets_go_first_even_when_the_locked_one_is_newer(env, shortfall_pushes):
    old_free = await _pocket(env, "OldFree", saved="1000", lock_until=None, age=10)
    new_locked = await _pocket(env, "NewLocked", saved="1000", age=0)
    _force(env, "4400")  # balance 600, pockets_total 2000: gap 1400
    assert _bal(env, old_free) == Decimal("0.00")
    assert _bal(env, new_locked) == Decimal("600.00")
    w = env.db.query(Wallet).filter_by(user_id=env.a).one()
    assert w.pockets_total == w.balance == Decimal("600.00")
    # The locked pocket gave up 400: its lock is lifted for that amount only.
    assert _row(env, new_locked).lock_until == LOCK_DAY
    assert shortfall_pushes.lifted == [(env.a, Decimal("1400.00"), ("NewLocked",))]


async def test_a_locked_pocket_is_left_whole_when_unlocked_money_is_enough(env, shortfall_pushes):
    free = await _pocket(env, "Free", saved="2000", lock_until=None, age=10)
    locked = await _pocket(env, "Locked", saved="1000", age=0)
    _force(env, "3000")  # balance 2000, total 3000: gap 1000, all from Free
    assert _bal(env, free) == Decimal("1000.00")
    assert _bal(env, locked) == Decimal("1000.00")
    assert shortfall_pushes.lifted == [] and len(shortfall_pushes.plain) == 1
    assert (
        env.db.query(Transaction)
        .filter(Transaction.meta["lock_lifted"].as_boolean().is_(True))
        .count()
        == 0
    )


async def test_last_resort_note_notice_and_partial_lift(env, shortfall_pushes):
    free = await _pocket(env, "Free", saved="500", lock_until=None, age=10)
    locked = await _pocket(env, "Locked", saved="1000", age=0)
    _force(env, "3800")  # balance 1200, total 1500: gap 300 -> all from Free (500)
    assert _bal(env, free) == Decimal("200.00") and _bal(env, locked) == Decimal("1000.00")
    assert shortfall_pushes.lifted == [] and len(shortfall_pushes.plain) == 1

    shortfall_pushes.plain.clear()
    _force(env, "800")  # balance 400, total 1200: gap 800 -> Free 200, Locked 600
    assert _bal(env, free) == Decimal("0.00")
    assert _bal(env, locked) == Decimal("400.00")
    assert _row(env, locked).lock_until == LOCK_DAY  # the rest stays locked
    assert shortfall_pushes.plain == []
    assert shortfall_pushes.lifted == [(env.a, Decimal("800.00"), ("Locked",))]
    w = env.db.query(Wallet).filter_by(user_id=env.a).one()
    assert w.pockets_total == w.balance == Decimal("400.00")

    rows = (
        env.db.query(Transaction)
        .filter(Transaction.meta["pocket_name"].as_string() == "Locked")
        .all()
    )
    lifted_rows = [t for t in rows if t.meta.get("lock_lifted")]
    assert len(lifted_rows) == 1
    meta = lifted_rows[0].meta
    assert meta["reason"] == "balance_correction"
    assert meta["note"] == (
        "Moved from your locked Locked pocket to cover a balance correction. "
        "The lock is lifted for this amount."
    )
    assert "lock_lifted=1" in meta["ops_alerts"][0]["detail"]
    assert pocket_mod.history_label(lifted_rows[0].type, meta) == "Moved from Locked, lock lifted"
    free_rows = [t for t in env.db.query(Transaction).all() if t.meta.get("pocket_name") == "Free"]
    assert all("lock_lifted" not in t.meta for t in free_rows)


async def test_a_break_in_progress_gives_way_before_a_full_lock(env, shortfall_pushes, breaks):
    full = await _pocket(env, "Full", saved="1000", age=0)
    breaking = await _pocket(env, "Breaking", saved="1000", age=10)
    _svc(env).request_break(env.a, breaking.id)
    _force(env, "4500")  # balance 500, total 2000: gap 1500
    assert _bal(env, breaking) == Decimal("0.00")
    assert _bal(env, full) == Decimal("500.00")
    assert shortfall_pushes.lifted[0][2] == ("Breaking", "Full")


async def test_every_pocket_locked_still_covers_the_whole_gap(env, shortfall_pushes):
    a = await _pocket(env, "Aaa", saved="1000", age=5)
    b = await _pocket(env, "Bbb", saved="1000", age=0)
    _force(env, "4000")  # balance 1000, total 2000: gap 1000, newest first
    assert _bal(env, b) == Decimal("0.00") and _bal(env, a) == Decimal("1000.00")
    w = env.db.query(Wallet).filter_by(user_id=env.a).one()
    assert w.pockets_total == w.balance


async def test_one_summed_lock_notice_per_transaction(env, shortfall_pushes):
    await _pocket(env, "Aaa", saved="1000", age=5)
    await _pocket(env, "Bbb", saved="1000", age=0)
    ws = WalletService(db=env.db)
    ws.debit(user_id=env.a, amount=Decimal("3500"), commit=False, forced=FORCED)  # gap 500
    ws.debit(user_id=env.a, amount=Decimal("400"), commit=False, forced=FORCED)  # gap 400 more
    env.db.commit()
    assert shortfall_pushes.plain == []
    assert shortfall_pushes.lifted == [(env.a, Decimal("900.00"), ("Bbb",))]


async def test_with_the_flag_off_locks_are_not_in_the_way(env, shortfall_pushes, monkeypatch):
    old = await _pocket(env, "Old", saved="1000", lock_until=None, age=10)
    new = await _pocket(env, "New", saved="1000", age=0)
    monkeypatch.setattr(settings, "POCKETS_ENABLED", False)
    _force(env, "4500")  # gap 1500: plain newest first, no lock words
    assert _bal(env, new) == Decimal("0.00") and _bal(env, old) == Decimal("500.00")
    assert shortfall_pushes.lifted == [] and len(shortfall_pushes.plain) == 1


async def test_a_payment_never_fails_for_lack_of_funds_because_of_a_lock(env, shortfall_pushes):
    """All the money is in locked pockets; a forced debit still succeeds and the
    ledger stays whole (pockets_total <= balance)."""
    await _pocket(env, "Aaa", saved="3000", age=0)
    await _pocket(env, "Bbb", saved="2000", age=1)
    _force(env, "5000")  # everything leaves: balance 0
    w = env.db.query(Wallet).filter_by(user_id=env.a).one()
    assert w.balance == Decimal("0.00") and w.pockets_total == Decimal("0.00")
    assert env.db.query(SavingsPocket).filter(SavingsPocket.balance > 0).count() == 0


# ── break, cancel, break again ───────────────────────────────────────────────


async def test_break_cancel_break_is_held_back_24_hours_from_the_first_request(env, breaks):
    p = await _pocket(env)
    svc = _svc(env)
    svc.request_break(env.a, p.id)
    _at(env, NOW + timedelta(hours=1))
    svc.cancel_break(env.a, p.id)
    row = _row(env, p)
    assert pocket_lock.aware(row.lock_break_next_at) == NOW + timedelta(hours=24)

    _at(env, NOW + timedelta(hours=2))
    with pytest.raises(PocketError) as exc:
        svc.request_break(env.a, p.id)
    assert exc.value.code == "POCKET_BREAK_COOLDOWN" and exc.value.status == 409
    assert exc.value.message == (
        "You cancelled a break on this pocket a short while ago. "
        "You can start a new one from 16 December 2026 at 10:00 am."
    )
    assert len(breaks) == 1  # the refused request sent no notice
    assert _row(env, p).lock_break_requested_at is None

    _at(env, NOW + timedelta(hours=24, seconds=1))
    svc.request_break(env.a, p.id)
    assert len(breaks) == 2
    assert _row(env, p).lock_break_requested_at is not None


async def test_cancelling_late_leaves_no_hold(env, breaks):
    p = await _pocket(env)
    svc = _svc(env)
    svc.request_break(env.a, p.id)
    _at(env, NOW + timedelta(hours=30))
    svc.cancel_break(env.a, p.id)  # 24 hours after the request has passed
    svc.request_break(env.a, p.id)  # allowed at once
    assert len(breaks) == 2


async def test_a_repeat_while_breaking_is_still_a_quiet_no_op(env, breaks):
    p = await _pocket(env)
    svc = _svc(env)
    first = svc.request_break(env.a, p.id).lock_break_effective_at
    _at(env, NOW + timedelta(hours=5))
    again = svc.request_break(env.a, p.id).lock_break_effective_at
    assert pocket_lock.aware(first) == pocket_lock.aware(again)
    assert len(breaks) == 1


async def test_the_limit_is_per_pocket(env, breaks):
    a = await _pocket(env, "Aaa")
    b = await _pocket(env, "Bbb")
    svc = _svc(env)
    svc.request_break(env.a, a.id)
    svc.cancel_break(env.a, a.id)
    svc.request_break(env.a, b.id)  # another pocket is not held back
    with pytest.raises(PocketError):
        svc.request_break(env.a, a.id)


async def test_a_fresh_lock_clears_the_hold_and_the_ready_marker(env, breaks):
    p = await _pocket(env)
    svc = _svc(env)
    svc.request_break(env.a, p.id)
    svc.cancel_break(env.a, p.id)
    env.db.query(SavingsPocket).filter_by(id=p.id).update(
        {"lock_ready_notified_at": NOW, "lock_until": None}
    )
    env.db.commit()
    svc.set_lock(env.a, p.id, "2027-03-01")
    row = _row(env, p)
    assert row.lock_break_next_at is None and row.lock_ready_notified_at is None


def test_cooldown_copy_is_plain():
    message = pocket_mod._lock_err("POCKET_BREAK_COOLDOWN", when="16 December 2026 at 10:00 am")
    text = message.message.lower()
    for bad in ("-", "–", "—", "interest", "penalty", "fee ", "earn"):
        assert bad not in text


# ── account deletion names the locked pocket ─────────────────────────────────


async def test_locked_pocket_deletion_message_names_the_pocket_and_the_way_out(env):
    p = await _pocket(env, "Rent")
    found = pocket_mod.locked_pockets_with_money(env.db, env.a, now=NOW)
    assert [x.id for x in found] == [p.id]
    message = pocket_mod.locked_pocket_deletion_message(found)
    assert message == (
        "Your Rent pocket is locked until 1 January 2027 and still holds money. "
        "Break the lock (it takes 48 hours, at no charge) or wait for the lock day, "
        "then move your money out of your account before deleting it."
    )
    two = pocket_mod.locked_pocket_deletion_message(found + found)
    assert two.startswith("Your Rent and Rent pockets are locked and still hold money.")
    assert "Break each lock" in two
    for bad in ("—", "–", "interest", "penalty", "fee "):
        assert bad not in message.lower() + two.lower()


async def test_deletion_message_for_a_running_break_says_when_it_is_done(env, breaks):
    p = await _pocket(env, "Rent")
    _svc(env).request_break(env.a, p.id)
    found = pocket_mod.locked_pockets_with_money(env.db, env.a, now=NOW)
    message = pocket_mod.locked_pocket_deletion_message(found, NOW)
    assert message == (
        "Your Rent pocket still holds money. Its lock break will be done on "
        "17 December 2026 at 10:00 am. After that, move your money out of your "
        "account before deleting it."
    )


async def test_only_pockets_in_force_with_money_count(env, breaks):
    held = await _pocket(env, "Held", saved="500")
    await _pocket(env, "Empty", saved=None)
    await _pocket(env, "Free", saved="500", lock_until=None)
    assert [x.id for x in pocket_mod.locked_pockets_with_money(env.db, env.a, now=NOW)] == [held.id]
    # The lock day has come: nothing in force.
    assert pocket_mod.locked_pockets_with_money(env.db, env.a, now=LOCK_OPENS) == []
    # A finished break: nothing in force either.
    _svc(env).request_break(env.a, held.id)
    assert pocket_mod.locked_pockets_with_money(env.db, env.a, now=NOW + timedelta(hours=49)) == []
