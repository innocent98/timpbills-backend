"""The free lock on a pocket (approved 2026-12-15): rules, races at the edges.

No fee, no penalty, no share of the saved money: a lock only delays moving the
money back, and breaking it costs 48 hours. These tests drive the real service
on the P2P test harness (``env.a`` has an Anchor wallet with ₦5,000).
"""
# ruff: noqa: F811  (pytest fixtures imported from the P2P test module)

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.core.config import settings
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.savings_pocket_entry import SavingsPocketEntry
from app.db.models.wallet import Wallet
from app.services import pocket_lock
from app.services import pocket_service as pocket_mod
from app.services.pocket_service import PocketError, PocketService
from app.services.wallet_service import ForcedDebit, WalletService
from tests.services.test_anchor_money_service_p2p import (  # noqa: F401 (fixtures)
    env,
    logs,
    notified,
)

# 10:00 in Lagos on Tuesday 15 December 2026.
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
TODAY = date(2026, 12, 15)
LOCK_DAY = date(2027, 1, 1)
LOCK_STARTS_OPEN = datetime(2026, 12, 31, 23, 0, tzinfo=UTC)  # 00:00 on 1 January in Lagos


@pytest.fixture(autouse=True)
def _pockets_on(monkeypatch):
    monkeypatch.setattr(settings, "POCKETS_ENABLED", True)


@pytest.fixture(autouse=True)
def _clock(env):
    env.clock["now"] = NOW


@pytest.fixture
def breaks(monkeypatch):
    sent: list[tuple] = []
    monkeypatch.setattr(
        pocket_mod, "_send_break_notice", lambda uid, name, ready: sent.append((uid, name, ready))
    )
    return sent


def _svc(env):
    return PocketService(env.db, env.redis, now=lambda: env.clock["now"], money=env.svc)


def _at(env, moment):
    env.clock["now"] = moment


def _pocket(env, **kw):
    kw.setdefault("name", "Rent")
    kw.setdefault("target_amount", "10000")
    kw.setdefault("colour", "green")
    return _svc(env).create(env.a, **kw)


async def _funded(env, amount="3000", **kw):
    p = _pocket(env, lock_until=kw.pop("lock_until", LOCK_DAY.isoformat()), **kw)
    await _svc(env).deposit(env.a, p.id, amount, key=f"dep-{p.id}")
    return p


def _refresh(env, p):
    env.db.expire_all()
    return env.db.get(SavingsPocket, p.id)


def _pockets_total(env):
    env.db.expire_all()
    return env.db.query(Wallet).filter_by(user_id=env.a).one().pockets_total


def _entries(env, p, kind=None):
    q = env.db.query(SavingsPocketEntry).filter_by(pocket_id=p.id)
    return (q.filter_by(kind=kind) if kind else q).count()


def _code(excinfo):
    return excinfo.value.code


# ── create: dates ────────────────────────────────────────────────────────────


def test_create_with_target_date_and_lock(env):
    p = _pocket(env, target_date="2027-06-30", lock_until="2027-03-01")
    p = _refresh(env, p)
    assert p.target_date == date(2027, 6, 30)
    assert p.lock_until == date(2027, 3, 1)
    assert p.lock_break_effective_at is None


def test_create_without_dates_is_unlocked(env):
    p = _refresh(env, _pocket(env))
    assert p.target_date is None and p.lock_until is None


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("2026-12-21", "POCKET_LOCK_TOO_SOON"),  # 6 days
        ("2026-12-15", "POCKET_LOCK_TOO_SOON"),
        ("2025-01-01", "POCKET_LOCK_TOO_SOON"),
        ("2028-12-16", "POCKET_LOCK_TOO_FAR"),  # one day past 24 months
        ("2099-01-01", "POCKET_LOCK_TOO_FAR"),
        ("next friday", "POCKET_LOCK_DATE_INVALID"),
        ("20270101", "POCKET_LOCK_DATE_INVALID"),
        ("2027-1-1", "POCKET_LOCK_DATE_INVALID"),
        ("2027-02-30", "POCKET_LOCK_DATE_INVALID"),
        ("2027-01-01T00:00:00", "POCKET_LOCK_DATE_INVALID"),
        (20270101, "POCKET_LOCK_DATE_INVALID"),
        (True, "POCKET_LOCK_DATE_INVALID"),
        (["2027-01-01"], "POCKET_LOCK_DATE_INVALID"),
    ],
)
def test_create_refuses_a_bad_lock_date(env, raw, code):
    with pytest.raises(PocketError) as e:
        _pocket(env, lock_until=raw)
    assert _code(e) == code and e.value.status == 400
    assert env.db.query(SavingsPocket).count() == 0


def test_lock_bounds_are_inclusive(env):
    _pocket(env, name="Soon", lock_until="2026-12-22")  # exactly 7 days
    _pocket(env, name="Far", lock_until="2028-12-15")  # exactly 24 months


@pytest.mark.parametrize("raw", ["2026-12-15", "2020-01-01", "2037-01-01", "soon", 5, "2027-13-01"])
def test_create_refuses_a_bad_target_date(env, raw):
    with pytest.raises(PocketError) as e:
        _pocket(env, target_date=raw)
    assert _code(e) == "POCKET_TARGET_DATE_INVALID"


def test_target_date_bounds(env):
    _pocket(env, name="Tomorrow", target_date="2026-12-16")
    _pocket(env, name="TenYears", target_date="2036-12-15")


def test_a_bad_lock_date_does_not_leave_a_pocket_behind(env):
    with pytest.raises(PocketError):
        _pocket(env, target_date="2027-06-30", lock_until="nope")
    assert env.db.query(SavingsPocket).count() == 0


# ── the lock refuses moves of the money, and nothing else ────────────────────


async def test_withdraw_is_refused_while_locked_and_nothing_moves(env):
    p = await _funded(env)
    with pytest.raises(PocketError) as e:
        await _svc(env).withdraw(env.a, p.id, "500", key="w1")
    assert (_code(e), e.value.status) == ("POCKET_LOCKED", 409)
    assert "1 January 2027" in e.value.message
    assert _refresh(env, p).balance == Decimal("3000.00")
    assert _pockets_total(env) == Decimal("3000.00")
    assert _entries(env, p, "withdrawal") == 0
    with pytest.raises(PocketError):  # "everything" is refused the same way
        await _svc(env).withdraw(env.a, p.id, None, key="w2")


async def test_a_refused_withdraw_does_not_burn_its_key(env):
    p = await _funded(env)
    with pytest.raises(PocketError):
        await _svc(env).withdraw(env.a, p.id, "500", key="w-retry")
    _at(env, LOCK_STARTS_OPEN)
    res = await _svc(env).withdraw(env.a, p.id, "500", key="w-retry")
    assert res.moved == Decimal("500.00") and not res.replayed


async def test_money_can_still_be_added_to_a_locked_pocket(env):
    p = await _funded(env, "1000")
    res = await _svc(env).deposit(env.a, p.id, "500", key="more")
    assert res.pocket.balance == Decimal("1500.00")


async def test_delete_with_money_is_refused_while_locked(env):
    p = await _funded(env)
    with pytest.raises(PocketError) as e:
        await _svc(env).close(env.a, p.id)
    assert _code(e) == "POCKET_LOCKED"
    assert _refresh(env, p).status == "open" and _pockets_total(env) == Decimal("3000.00")


async def test_delete_of_an_empty_locked_pocket_is_allowed(env):
    p = _pocket(env, lock_until=LOCK_DAY.isoformat())
    res = await _svc(env).close(env.a, p.id)
    assert res.pocket.status == "closed" and res.transaction is None


async def test_an_empty_locked_pocket_answers_empty_not_locked(env):
    p = _pocket(env, lock_until=LOCK_DAY.isoformat())
    with pytest.raises(PocketError) as e:
        await _svc(env).withdraw(env.a, p.id, None, key="w0")
    assert _code(e) == "POCKET_EMPTY"


async def test_a_withdrawal_made_before_the_lock_still_replays(env):
    p = _pocket(env)
    await _svc(env).deposit(env.a, p.id, "1000", key="d1")
    first = await _svc(env).withdraw(env.a, p.id, "400", key="w-old")
    _svc(env).set_lock(env.a, p.id, LOCK_DAY.isoformat())
    again = await _svc(env).withdraw(env.a, p.id, "400", key="w-old")
    assert again.replayed and again.moved == first.moved
    assert _entries(env, p, "withdrawal") == 1


async def test_a_forced_shortfall_move_is_never_blocked_by_the_lock(env):
    """The shortfall rule restores ``pockets_total <= balance`` after a debit
    that could not be refused. It is not the customer withdrawing."""
    p = await _funded(env, "4500")
    WalletService(db=env.db).debit(
        user_id=env.a, amount=Decimal("1000.00"), forced=ForcedDebit.anchor_mirror
    )
    env.db.commit()
    p = _refresh(env, p)
    assert p.balance == Decimal("4000.00")  # ₦5,000 - ₦1,000 left for pockets
    assert _entries(env, p, "shortfall") == 1
    assert pocket_mod.lock_state_of(p, NOW) is pocket_lock.LockState.locked


# ── the lock date ────────────────────────────────────────────────────────────


async def test_withdraw_on_the_exact_lock_date(env):
    p = await _funded(env)
    _at(env, LOCK_STARTS_OPEN - timedelta(seconds=1))  # 23:59:59 on 31 December
    with pytest.raises(PocketError) as e:
        await _svc(env).withdraw(env.a, p.id, "100", key="w-early")
    assert _code(e) == "POCKET_LOCKED"
    _at(env, LOCK_STARTS_OPEN)  # 00:00:00 on 1 January in Lagos
    res = await _svc(env).withdraw(env.a, p.id, "100", key="w-on-day")
    assert res.moved == Decimal("100.00")


async def test_delete_on_the_lock_date_returns_the_money(env):
    p = await _funded(env)
    _at(env, LOCK_STARTS_OPEN)
    res = await _svc(env).close(env.a, p.id)
    assert res.moved == Decimal("3000.00") and res.pocket.status == "closed"


# ── breaking the lock ────────────────────────────────────────────────────────


async def test_break_then_wait_48_hours(env, breaks):
    p = await _funded(env)
    p = _svc(env).request_break(env.a, p.id)
    ready = NOW + timedelta(hours=48)
    assert pocket_lock.aware(p.lock_break_effective_at) == ready
    assert pocket_lock.aware(p.lock_break_requested_at) == NOW
    assert len(breaks) == 1 and breaks[0][1] == "Rent"
    assert breaks[0][2] == "17 December 2026 at 10:00 am"

    _at(env, NOW + timedelta(hours=1))
    with pytest.raises(PocketError) as e:
        await _svc(env).withdraw(env.a, p.id, "100", key="w-b1")
    assert _code(e) == "POCKET_LOCK_BREAKING" and "17 December 2026" in e.value.message
    with pytest.raises(PocketError):
        await _svc(env).close(env.a, p.id)

    _at(env, ready - timedelta(seconds=1))
    with pytest.raises(PocketError) as e:
        await _svc(env).withdraw(env.a, p.id, "100", key="w-b2")
    assert _code(e) == "POCKET_LOCK_BREAKING"

    _at(env, ready)
    res = await _svc(env).withdraw(env.a, p.id, None, key="w-b3")
    assert res.moved == Decimal("3000.00")


async def test_a_finished_break_leaves_the_pocket_unlocked_for_good(env, breaks):
    p = await _funded(env)
    _svc(env).request_break(env.a, p.id)
    _at(env, NOW + timedelta(days=3))
    state = pocket_mod.lock_state_of(_refresh(env, p), env.clock["now"])
    assert state is pocket_lock.LockState.none
    _at(env, NOW + timedelta(days=10))
    res = await _svc(env).withdraw(env.a, p.id, "100", key="later")
    assert res.moved == Decimal("100.00")


async def test_a_second_break_changes_nothing_and_sends_no_second_notice(env, breaks):
    p = await _funded(env)
    first = _svc(env).request_break(env.a, p.id)
    stamp = (first.lock_break_requested_at, first.lock_break_effective_at)
    _at(env, NOW + timedelta(hours=30))
    second = _svc(env).request_break(env.a, p.id)
    assert (second.lock_break_requested_at, second.lock_break_effective_at) == stamp
    assert len(breaks) == 1


async def test_cancel_keeps_the_lock_and_asking_again_starts_a_fresh_wait(env, breaks):
    p = await _funded(env)
    _svc(env).request_break(env.a, p.id)
    _at(env, NOW + timedelta(hours=40))
    p = _svc(env).cancel_break(env.a, p.id)
    assert p.lock_break_effective_at is None and p.lock_break_requested_at is None
    _at(env, NOW + timedelta(hours=60))  # past the first break's end
    with pytest.raises(PocketError) as e:
        await _svc(env).withdraw(env.a, p.id, "100", key="w-c1")
    assert _code(e) == "POCKET_LOCKED"
    p = _svc(env).request_break(env.a, p.id)
    assert pocket_lock.aware(p.lock_break_effective_at) == NOW + timedelta(hours=108)
    assert len(breaks) == 2


def test_cancel_with_no_break_is_refused(env):
    p = _pocket(env, lock_until=LOCK_DAY.isoformat())
    with pytest.raises(PocketError) as e:
        _svc(env).cancel_break(env.a, p.id)
    assert (_code(e), e.value.status) == ("POCKET_BREAK_NOT_PENDING", 409)


async def test_cancel_after_the_break_finished_is_refused(env, breaks):
    p = await _funded(env)
    _svc(env).request_break(env.a, p.id)
    _at(env, NOW + timedelta(hours=48))  # the exact moment the money is movable
    with pytest.raises(PocketError) as e:
        _svc(env).cancel_break(env.a, p.id)
    assert _code(e) == "POCKET_BREAK_NOT_PENDING"
    res = await _svc(env).withdraw(env.a, p.id, "100", key="w-after")
    assert res.moved == Decimal("100.00")


def test_break_on_an_unlocked_pocket_is_refused(env):
    p = _pocket(env)
    with pytest.raises(PocketError) as e:
        _svc(env).request_break(env.a, p.id)
    assert (_code(e), e.value.status) == ("POCKET_NOT_LOCKED", 409)


def test_break_on_a_lock_that_has_ended_is_refused(env):
    p = _pocket(env, lock_until=LOCK_DAY.isoformat())
    _at(env, LOCK_STARTS_OPEN)
    with pytest.raises(PocketError) as e:
        _svc(env).request_break(env.a, p.id)
    assert _code(e) == "POCKET_NOT_LOCKED"


def test_break_never_outlasts_the_lock_itself(env, breaks):
    p = _pocket(env, lock_until=LOCK_DAY.isoformat())
    _at(env, LOCK_STARTS_OPEN - timedelta(hours=5))
    p = _svc(env).request_break(env.a, p.id)
    assert pocket_lock.aware(p.lock_break_effective_at) == LOCK_STARTS_OPEN


# ── setting a lock later ─────────────────────────────────────────────────────


def test_lock_an_unlocked_pocket(env):
    p = _pocket(env)
    p = _svc(env).set_lock(env.a, p.id, "2027-03-01")
    assert _refresh(env, p).lock_until == date(2027, 3, 1)


def test_lock_validates_the_date(env):
    p = _pocket(env)
    for raw, code in (
        (None, "POCKET_LOCK_DATE_INVALID"),
        ("2026-12-20", "POCKET_LOCK_TOO_SOON"),
        ("2029-01-01", "POCKET_LOCK_TOO_FAR"),
    ):
        with pytest.raises(PocketError) as e:
            _svc(env).set_lock(env.a, p.id, raw)
        assert _code(e) == code
    assert _refresh(env, p).lock_until is None


def test_a_locked_pocket_cannot_be_locked_to_another_date(env):
    p = _pocket(env, lock_until=LOCK_DAY.isoformat())
    with pytest.raises(PocketError) as e:
        _svc(env).set_lock(env.a, p.id, "2027-05-01")
    assert (_code(e), e.value.status) == ("POCKET_ALREADY_LOCKED", 409)
    assert _refresh(env, p).lock_until == LOCK_DAY


def test_asking_for_the_same_lock_again_is_a_safe_retry(env):
    p = _pocket(env, lock_until=LOCK_DAY.isoformat())
    p = _svc(env).set_lock(env.a, p.id, LOCK_DAY.isoformat())
    assert _refresh(env, p).lock_until == LOCK_DAY


def test_a_pocket_being_broken_cannot_be_relocked(env, breaks):
    p = _pocket(env, lock_until=LOCK_DAY.isoformat())
    _svc(env).request_break(env.a, p.id)
    with pytest.raises(PocketError) as e:
        _svc(env).set_lock(env.a, p.id, LOCK_DAY.isoformat())
    assert _code(e) == "POCKET_ALREADY_LOCKED"


def test_a_pocket_can_be_locked_again_after_a_break_or_an_ended_lock(env, breaks):
    p = _pocket(env, lock_until=LOCK_DAY.isoformat())
    _svc(env).request_break(env.a, p.id)
    _at(env, NOW + timedelta(hours=49))
    p = _svc(env).set_lock(env.a, p.id, "2027-06-01")
    p = _refresh(env, p)
    assert p.lock_until == date(2027, 6, 1) and p.lock_break_effective_at is None
    assert pocket_mod.lock_state_of(p, env.clock["now"]) is pocket_lock.LockState.locked

    _at(env, datetime(2027, 6, 1, 0, 0, tzinfo=UTC))  # the new lock has ended
    p = _svc(env).set_lock(env.a, p.id, "2027-09-01")
    assert _refresh(env, p).lock_until == date(2027, 9, 1)


def test_another_users_pocket_is_not_found(env):
    p = _pocket(env)
    for call in (
        lambda: _svc(env).set_lock(env.b, p.id, "2027-03-01"),
        lambda: _svc(env).request_break(env.b, p.id),
        lambda: _svc(env).cancel_break(env.b, p.id),
    ):
        with pytest.raises(PocketError) as e:
            call()
        assert _code(e) == "POCKET_NOT_FOUND"


# ── edit the target date ─────────────────────────────────────────────────────


def test_update_sets_changes_and_clears_the_target_date(env):
    p = _pocket(env)
    p = _svc(env).update(env.a, p.id, target_date="2027-06-30")
    assert _refresh(env, p).target_date == date(2027, 6, 30)
    _svc(env).update(env.a, p.id, name="Rent 2")  # left out: unchanged
    assert _refresh(env, p).target_date == date(2027, 6, 30)
    _svc(env).update(env.a, p.id, target_date=None)  # null: cleared
    assert _refresh(env, p).target_date is None
    with pytest.raises(PocketError) as e:
        _svc(env).update(env.a, p.id, target_date="2020-01-01")
    assert _code(e) == "POCKET_TARGET_DATE_INVALID"


async def test_the_target_date_can_change_while_locked(env):
    p = await _funded(env)
    p = _svc(env).update(env.a, p.id, target_date="2028-01-01")
    assert _refresh(env, p).target_date == date(2028, 1, 1)


# ── the flag ─────────────────────────────────────────────────────────────────


async def test_flag_off_does_not_strand_locked_money(env, monkeypatch):
    p = await _funded(env)
    monkeypatch.setattr(settings, "POCKETS_ENABLED", False)
    res = await _svc(env).withdraw(env.a, p.id, "1000", key="w-off")
    assert res.moved == Decimal("1000.00")
    res = await _svc(env).close(env.a, p.id)
    assert res.moved == Decimal("2000.00")


def test_flag_off_refuses_new_locks_and_dates(env, monkeypatch):
    p = _pocket(env)
    monkeypatch.setattr(settings, "POCKETS_ENABLED", False)
    with pytest.raises(PocketError) as e:
        _svc(env).set_lock(env.a, p.id, "2027-03-01")
    assert _code(e) == "FEATURE_DISABLED"
    with pytest.raises(PocketError) as e:
        _svc(env).update(env.a, p.id, target_date="2027-03-01")
    assert _code(e) == "FEATURE_DISABLED"


# ── copy ─────────────────────────────────────────────────────────────────────


def test_copy_has_no_dashes_and_no_interest_words():
    from app.services.notification_service import NotificationEvent, _push_copy

    texts = [
        message
        for code, (_status, message) in pocket_mod.ERRORS.items()
        if code.startswith(("POCKET_LOCK", "POCKET_BREAK", "POCKET_ALREADY", "POCKET_NOT_LOCKED"))
        or code == "POCKET_TARGET_DATE_INVALID"
    ]
    copy = _push_copy(
        NotificationEvent.pocket_lock_break_started,
        {"name": "Rent", "ready": "17 December 2026 at 10:00 am"},
    )
    texts += [copy.title, copy.body]
    assert len(texts) >= 10
    for text in texts:
        for bad in ("-", "–", "—", "interest", "penalty", "fee ", "earn"):
            assert bad not in text.lower(), (bad, text)


def test_locked_message_says_no_charge():
    msg = pocket_mod._lock_err("POCKET_LOCKED", until="1 January 2027").message
    assert msg.startswith("This pocket is locked until 1 January 2027.")
    assert "no charge" in msg and "48 hours" in msg


# ── the pure rules ───────────────────────────────────────────────────────────


def test_add_months_clamps_to_the_month_end():
    assert pocket_lock.add_months(date(2027, 1, 31), 1) == date(2027, 2, 28)
    assert pocket_lock.add_months(date(2028, 1, 31), 1) == date(2028, 2, 29)
    assert pocket_lock.add_months(date(2026, 12, 15), 24) == date(2028, 12, 15)
    assert pocket_lock.add_months(date(2026, 11, 30), 3) == date(2027, 2, 28)


def test_parse_day_is_strict():
    assert pocket_lock.parse_day("2027-03-01") == date(2027, 3, 1)
    assert pocket_lock.parse_day(" 2027-03-01 ") == date(2027, 3, 1)
    assert pocket_lock.parse_day(date(2027, 3, 1)) == date(2027, 3, 1)
    for bad in ("20270301", "2027-3-1", "", None, 1, datetime(2027, 3, 1), "2027-03-01x"):
        assert pocket_lock.parse_day(bad) is None


def test_lock_state_reads_naive_datetimes_as_utc():
    ready = datetime(2026, 12, 17, 9, 0)  # SQLite hands back no zone
    until = date(2027, 1, 1)
    assert pocket_lock.lock_state(until, ready, NOW) is pocket_lock.LockState.breaking
    assert (
        pocket_lock.lock_state(until, ready, datetime(2026, 12, 17, 9, 0, tzinfo=UTC))
        is pocket_lock.LockState.none
    )


def test_lagos_day_boundary():
    assert pocket_lock.today_lagos(datetime(2026, 12, 31, 22, 59, 59, tzinfo=UTC)) == date(
        2026, 12, 31
    )
    assert pocket_lock.today_lagos(datetime(2026, 12, 31, 23, 0, tzinfo=UTC)) == date(2027, 1, 1)
