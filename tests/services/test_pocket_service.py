"""Savings pockets service (plan Task P2): moves, locks, holds, shortfall.

Users come from the P2P test module: ``env.a`` has an Anchor wallet with
₦5,000 (and ₦5,000 at the fake Anchor), ``env.b`` ₦100.
"""
# ruff: noqa: F811  (pytest fixtures imported from the P2P test module)

from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.config import settings
from app.core.security import hash_password
from app.db.models._enums import (
    PocketEntryKind,
    SpendLockReason,
    TransactionStatus,
    TransactionType,
    UserAccessState,
    WalletProvider,
)
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.app_setting import AppSetting
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.savings_pocket_entry import SavingsPocketEntry
from app.db.models.transaction import Transaction
from app.db.models.transaction_fact import TransactionFact
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services import pocket_service as pocket_mod
from app.services.pocket_service import PocketError, PocketService
from app.services.wallet_hold_service import WalletHoldService
from app.services.wallet_service import ForcedDebit, InsufficientBalance, WalletService
from tests.services.test_anchor_money_service_p2p import (  # noqa: F401 (fixtures)
    DEP_A,
    _bal,
    _enabled,
    _unknown,
    logs,
    env,
    notified,
)


# Shortfall tests mirror money Anchor already moved: a debit that cannot be
# refused, so it names its cause (lead condition 2).
FORCED = ForcedDebit.anchor_mirror


@pytest.fixture(autouse=True)
def _pockets_on(monkeypatch):
    monkeypatch.setattr(settings, "POCKETS_ENABLED", True)


@pytest.fixture
def notices(monkeypatch):
    sent: list[tuple] = []
    monkeypatch.setattr(
        pocket_mod, "_send_shortfall_notice", lambda uid, amount: sent.append((uid, amount))
    )
    return sent


def _svc(env):
    return PocketService(env.db, env.redis, now=lambda: env.clock["now"], money=env.svc)


def _pocket(env, name="Rent", target="10000", colour="green", user=None):
    return _svc(env).create(user or env.a, name=name, target_amount=target, colour=colour)


def _wallet(env, uid=None):
    env.db.expire_all()
    return env.db.query(Wallet).filter_by(user_id=uid or env.a).one()


def _naive(dt):
    return dt.replace(tzinfo=None)  # SQLite drops the zone


def _code(exc_info):
    return exc_info.value.code


def _available(env, uid=None):
    env.db.expire_all()
    return WalletService(db=env.db).available_balance(user_id=uid or env.a)


def _comp(db):
    a = AdminUser(
        email="comp@example.com",
        password_hash=hash_password("pw"),
        full_name="Comp",
        role=AdminRole.compliance,
    )
    db.add(a)
    db.commit()
    return a


def _hold(env, amount, *, notify=True):
    WalletHoldService.place(
        env.db,
        actor=_comp(env.db),
        user_id=env.a,
        amount=amount,
        reason_code="transfer_recall",
        note="disputed",
        notify=notify,
        notify_off_reason=None if notify else "silent for the capture test",
    )
    env.db.commit()


# ── create and edit ──────────────────────────────────────────────────────────


def test_create_cleans_and_validates(env):
    p = _pocket(env, name="  School   fees ", target="1000", colour="violet")
    assert (p.name, p.target_amount, p.colour, p.balance) == (
        "School fees",
        Decimal("1000.00"),
        "violet",
        Decimal("0.00"),
    )
    svc = _svc(env)
    for kwargs, code in (
        ({"name": "R"}, "POCKET_NAME_INVALID"),
        ({"name": "x" * 31}, "POCKET_NAME_INVALID"),
        ({"name": "Rent​"}, "POCKET_NAME_INVALID"),
        ({"name": 7}, "POCKET_NAME_INVALID"),
        ({"target_amount": "999.99"}, "POCKET_TARGET_TOO_LOW"),
        ({"target_amount": "100000000.01"}, "POCKET_TARGET_TOO_HIGH"),
        ({"target_amount": "1000.001"}, "POCKET_TARGET_INVALID"),
        ({"target_amount": 1000.555}, "POCKET_TARGET_INVALID"),
        ({"target_amount": [1000]}, "POCKET_TARGET_INVALID"),
        ({"target_amount": "1e30"}, "POCKET_TARGET_INVALID"),
        ({"target_amount": "NaN"}, "POCKET_TARGET_INVALID"),
        ({"colour": "blue"}, "POCKET_COLOUR_INVALID"),
    ):
        args = {"name": "Rent", "target_amount": "5000", "colour": "green", **kwargs}
        with pytest.raises(PocketError) as exc:
            svc.create(env.a, **args)
        assert _code(exc) == code
    with pytest.raises(PocketError) as exc:
        svc.create(env.a, name="Rent", target_amount="500", colour="green")
    assert exc.value.message == "Your target must be at least ₦1,000."


def test_max_open_pockets(env):
    env.db.add(AppSetting(key="pockets_max_open", value="2"))
    env.db.commit()
    _pocket(env, name="One")
    p2 = _pocket(env, name="Two")
    with pytest.raises(PocketError) as exc:
        _pocket(env, name="Three")
    assert _code(exc) == "POCKET_LIMIT_REACHED" and exc.value.status == 409
    assert exc.value.message == "You can have up to 2 pockets."


async def test_closed_pocket_frees_a_place(env):
    env.db.add(AppSetting(key="pockets_max_open", value="1"))
    env.db.commit()
    p = _pocket(env)
    await _svc(env).close(env.a, p.id)
    _pocket(env, name="Again")


def test_update_fields_and_goal(env):
    p = _pocket(env, target="5000")
    svc = _svc(env)
    p = svc.update(env.a, p.id, name="New phone", colour="ink")
    assert (p.name, p.colour, p.target_amount) == ("New phone", "ink", Decimal("5000.00"))
    with pytest.raises(PocketError) as exc:
        svc.update(env.a, p.id, target_amount="10")
    assert _code(exc) == "POCKET_TARGET_TOO_LOW"


def test_other_users_pocket_is_not_found(env):
    p = _pocket(env)
    with pytest.raises(PocketError) as exc:
        _svc(env).update(env.b, p.id, name="Mine")
    assert _code(exc) == "POCKET_NOT_FOUND" and exc.value.status == 404


# ── deposit ──────────────────────────────────────────────────────────────────


async def test_deposit_moves_no_anchor_money_and_keeps_balance(env):
    p = _pocket(env)
    res = await _svc(env).deposit(env.a, p.id, "1000.00", key="k-dep-1")
    assert res.moved == Decimal("1000.00") and res.available_balance == Decimal("4000.00")
    w = _wallet(env)
    assert (w.balance, w.pockets_total) == (Decimal("5000.00"), Decimal("1000.00"))
    assert env.fake._balances[DEP_A] == 500_000  # nothing moved at Anchor
    assert env.fake._transfers == {}
    assert env.db.query(AnchorBookTransfer).count() == 0
    tx = res.transaction
    assert tx.type == TransactionType.pocket_deposit and tx.status == TransactionStatus.success
    assert tx.meta == {"pocket_id": str(p.id), "pocket_name": "Rent", "pocket_colour": "green"}
    assert "TMPK" in tx.reference
    entry = env.db.query(SavingsPocketEntry).one()
    assert (entry.kind, entry.amount, entry.pocket_balance_after, entry.transaction_id) == (
        "deposit",
        Decimal("1000.00"),
        Decimal("1000.00"),
        tx.id,
    )
    fact = env.db.get(TransactionFact, tx.id)
    assert (fact.direction, fact.counterparty_key) == ("internal", f"pocket:{p.id}")


async def test_deposit_refused_above_available(env):
    p = _pocket(env)
    with pytest.raises(PocketError) as exc:
        await _svc(env).deposit(env.a, p.id, "5000.01", key="k1")
    assert _code(exc) == "INSUFFICIENT_BALANCE" and exc.value.status == 402
    await _svc(env).deposit(env.a, p.id, "5000.00", key="k2")
    assert _available(env) == Decimal("0.00")
    with pytest.raises(PocketError):
        await _svc(env).deposit(env.a, p.id, "100.00", key="k3")
    assert env.db.query(SavingsPocketEntry).count() == 1


async def test_deposit_amount_rules(env):
    p = _pocket(env)
    svc = _svc(env)
    for amount, code in (
        ("99.99", "POCKET_AMOUNT_TOO_LOW"),
        ("0", "POCKET_AMOUNT_INVALID"),
        ("-100", "POCKET_AMOUNT_INVALID"),
        ("100.001", "POCKET_AMOUNT_INVALID"),
        (150.555, "POCKET_AMOUNT_INVALID"),
        ("1e30", "POCKET_AMOUNT_INVALID"),
        (True, "POCKET_AMOUNT_INVALID"),
    ):
        with pytest.raises(PocketError) as exc:
            await svc.deposit(env.a, p.id, amount, key=None)
        assert _code(exc) == code
    with pytest.raises(PocketError) as exc:
        await svc.deposit(env.a, p.id, "50", key=None)
    assert exc.value.message == "Add at least ₦100 at a time."


async def test_deposit_counts_in_flight_bank_transfer(env):
    """Review Focus 1: an outbound whose outcome is unknown has not reached
    the mirror; a deposit must not promise that money again."""
    from tests.services.test_anchor_money_service_bank import BEN

    env.db.add(AppSetting(key="anchor_bank_out_enabled", value="true"))
    env.db.commit()
    env.fake.fail_next_nip_create(503)
    await env.svc.send_bank_transfer(
        user_id=env.a,
        beneficiary=BEN,
        amount=Decimal("4000.00"),
        narration=None,
        expected_fee=Decimal("0.00"),
        idem_key="bank-1",
    )
    assert _bal(env, env.a) == Decimal("5000.00")  # mirror not yet debited
    assert env.svc.in_flight_outbound_total(env.a) == Decimal("4000.00")
    p = _pocket(env)
    with pytest.raises(PocketError) as exc:
        await _svc(env).deposit(env.a, p.id, "1000.01", key="k1")
    assert _code(exc) == "INSUFFICIENT_BALANCE"
    await _svc(env).deposit(env.a, p.id, "1000.00", key="k2")


async def test_in_flight_leaves_out_a_nip_fee_already_paid(env):
    """Review finding 6: the fee is its own book debit, paid and mirrored
    before the NIP row exists, so the row's fee must not count again."""
    from app.db.models.anchor_nip_transfer import AnchorNipTransfer
    from tests.services.test_anchor_money_service_bank import BEN

    env.db.add(AppSetting(key="anchor_bank_out_enabled", value="true"))
    env.db.commit()
    env.fake.fail_next_nip_create(503)
    await env.svc.send_bank_transfer(
        user_id=env.a,
        beneficiary=BEN,
        amount=Decimal("4000.00"),
        narration=None,
        expected_fee=Decimal("0.00"),
        idem_key="bank-1",
    )
    row = env.db.query(AnchorNipTransfer).filter_by(user_id=env.a).one()
    row.fee_kobo, row.levy_kobo = 2_500, 5_000
    env.db.commit()
    assert env.svc.in_flight_outbound_total(env.a) == Decimal("4050.00")


async def test_deposit_counts_in_flight_p2p(env):
    await _unknown(env, "4500.00")  # a user to user send left ``sending``
    assert env.svc.in_flight_outbound_total(env.a) == Decimal("4500.00")
    p = _pocket(env)
    with pytest.raises(PocketError) as exc:
        await _svc(env).deposit(env.a, p.id, "501.00", key="k1")
    assert _code(exc) == "INSUFFICIENT_BALANCE"
    await _svc(env).deposit(env.a, p.id, "500.00", key="k2")


async def test_deposit_refused_while_money_lock_held(env):
    p = _pocket(env)
    await env.redis.set(f"anchor:money:{env.a}", "someone", ex=30)
    with pytest.raises(PocketError) as exc:
        await _svc(env).deposit(env.a, p.id, "100", key="k1")
    assert _code(exc) == "TX_IN_FLIGHT" and exc.value.status == 409
    assert _wallet(env).pockets_total == Decimal("0.00")


async def test_deposit_cannot_leave_hold_uncovered(env):
    """Review Focus 3: a hold the customer was told about caps deposits."""
    p = _pocket(env)
    _hold(env, "4000.00")
    with pytest.raises(PocketError) as exc:
        await _svc(env).deposit(env.a, p.id, "1000.01", key="k1")
    assert _code(exc) == "INSUFFICIENT_BALANCE"
    await _svc(env).deposit(env.a, p.id, "1000.00", key="k2")
    assert _available(env) == Decimal("0.00")


async def test_silent_hold_cannot_be_measured_by_a_deposit(env):
    """Security review: a deposit is free and reversible, so refusing it at a
    silent hold would let the customer find the hold's size. The deposit is
    capped by the shown balance; the hold still stops every spend."""
    p = _pocket(env)
    _hold(env, "4000.00", notify=False)
    res = await _svc(env).deposit(env.a, p.id, "4500.00", key="k1")
    assert res.available_balance == Decimal("500.00")  # what the customer sees
    assert _available(env) == Decimal("0.00")  # the true figure
    with pytest.raises(InsufficientBalance):
        WalletService(db=env.db).debit(user_id=env.a, amount=Decimal("0.01"), respect_holds=True)
    # Moving it back does not free the held money either.
    await _svc(env).withdraw(env.a, p.id, key="k2")
    assert _available(env) == Decimal("1000.00")
    assert _bal(env, env.a) == Decimal("5000.00")


async def test_idempotent_deposit_same_key(env):
    p = _pocket(env)
    svc = _svc(env)
    first = await svc.deposit(env.a, p.id, "300", key="same")
    again = await svc.deposit(env.a, p.id, "300", key="same")
    assert again.replayed and again.transaction.id == first.transaction.id
    assert _wallet(env).pockets_total == Decimal("300.00")
    assert env.db.query(SavingsPocketEntry).count() == 1
    with pytest.raises(PocketError) as exc:
        await svc.deposit(env.a, p.id, "400", key="same")
    assert _code(exc) == "POCKET_KEY_REUSED"
    other = _pocket(env, name="Other")
    with pytest.raises(PocketError) as exc:
        await svc.deposit(env.a, other.id, "300", key="same")
    assert _code(exc) == "POCKET_KEY_REUSED"
    # another user may use the same key
    env.db.query(Wallet).filter_by(user_id=env.b).update({"balance": Decimal("1000.00")})
    env.db.commit()
    pb = _pocket(env, user=env.b)
    await svc.deposit(env.b, pb.id, "300", key="same")


async def test_goal_reached_set_once(env):
    p = _pocket(env, target="1000")
    svc = _svc(env)
    await svc.deposit(env.a, p.id, "999", key="a")
    assert env.db.get(SavingsPocket, p.id).goal_reached_at is None
    t0 = env.clock["now"]
    await svc.deposit(env.a, p.id, "100", key="b")
    assert _naive(env.db.get(SavingsPocket, p.id).goal_reached_at) == _naive(t0)
    env.clock["now"] = t0 + timedelta(days=1)
    await svc.withdraw(env.a, p.id, "500", key="c")
    await svc.deposit(env.a, p.id, "500", key="d")
    # never moved or cleared
    assert _naive(env.db.get(SavingsPocket, p.id).goal_reached_at) == _naive(t0)


async def test_deposit_into_closed_pocket(env):
    p = _pocket(env)
    await _svc(env).close(env.a, p.id)
    with pytest.raises(PocketError) as exc:
        await _svc(env).deposit(env.a, p.id, "100", key="k")
    assert _code(exc) == "POCKET_CLOSED"


# ── withdraw and close ───────────────────────────────────────────────────────


async def test_withdraw_part_and_all_when_amount_omitted(env):
    p = _pocket(env)
    svc = _svc(env)
    await svc.deposit(env.a, p.id, "1000", key="d")
    part = await svc.withdraw(env.a, p.id, "250.50", key="w1")
    assert part.moved == Decimal("250.50") and part.pocket.balance == Decimal("749.50")
    assert part.transaction.type == TransactionType.pocket_withdrawal
    rest = await svc.withdraw(env.a, p.id, None, key="w2")
    assert rest.moved == Decimal("749.50")
    w = _wallet(env)
    assert (w.balance, w.pockets_total) == (Decimal("5000.00"), Decimal("0.00"))
    assert _available(env) == Decimal("5000.00")
    with pytest.raises(PocketError) as exc:
        await svc.withdraw(env.a, p.id, None, key="w3")
    assert _code(exc) == "POCKET_EMPTY"


async def test_withdraw_above_pocket_balance(env):
    p = _pocket(env)
    await _svc(env).deposit(env.a, p.id, "100", key="d")
    with pytest.raises(PocketError) as exc:
        await _svc(env).withdraw(env.a, p.id, "100.01", key="w")
    assert _code(exc) == "POCKET_AMOUNT_ABOVE_BALANCE" and exc.value.status == 422


async def test_withdraw_allowed_under_hold(env):
    p = _pocket(env)
    await _svc(env).deposit(env.a, p.id, "1000", key="d")
    _hold(env, "4500.00")  # a hold may cover money that is in pockets
    assert _available(env) == Decimal("0.00")
    await _svc(env).withdraw(env.a, p.id, None, key="w")
    assert _available(env) == Decimal("500.00")  # back in the balance, still held


async def test_close_moves_money_back_then_closes(env):
    p = _pocket(env)
    await _svc(env).deposit(env.a, p.id, "700", key="d")
    res = await _svc(env).close(env.a, p.id)
    assert res.moved == Decimal("700.00")
    env.db.expire_all()
    closed = env.db.get(SavingsPocket, p.id)
    assert closed.status == "closed" and closed.closed_at is not None
    assert closed.balance == Decimal("0.00")
    assert res.transaction.meta["reason"] == "pocket_deleted"
    kinds = [
        e.kind for e in env.db.query(SavingsPocketEntry).order_by(SavingsPocketEntry.created_at)
    ]
    assert kinds == ["deposit", "close"]
    assert _wallet(env).pockets_total == Decimal("0.00")
    assert _svc(env).list_open(env.a) == []
    with pytest.raises(PocketError) as exc:
        await _svc(env).close(env.a, p.id)
    assert _code(exc) == "POCKET_CLOSED"


async def test_close_empty_pocket_writes_no_entry(env):
    p = _pocket(env)
    res = await _svc(env).close(env.a, p.id)
    assert res.moved == Decimal("0.00") and res.transaction is None
    assert env.db.query(SavingsPocketEntry).count() == 0


# ── who may use pockets ──────────────────────────────────────────────────────


def _set_state(env, state):
    env.db.query(User).filter_by(id=env.a).update({"access_state": state})
    env.db.commit()


async def test_restricted_user_can_move_both_ways(env):
    p = _pocket(env)
    _set_state(env, UserAccessState.restricted)
    await _svc(env).deposit(env.a, p.id, "500", key="d")
    await _svc(env).withdraw(env.a, p.id, None, key="w")
    _pocket(env, name="Second")


@pytest.mark.parametrize("state", [UserAccessState.suspended, UserAccessState.closed])
async def test_suspended_user_refused(env, state):
    p = _pocket(env)
    _set_state(env, state)
    for call in (
        _svc(env).deposit(env.a, p.id, "500", key="d"),
        _svc(env).withdraw(env.a, p.id, None, key="w"),
        _svc(env).close(env.a, p.id),
    ):
        with pytest.raises(PocketError) as exc:
            await call
        assert _code(exc) == "ACCOUNT_RESTRICTED" and exc.value.status == 423
    with pytest.raises(PocketError):
        _pocket(env, name="Other")


def test_paystack_wallet_refused(env):
    env.db.query(Wallet).filter_by(user_id=env.a).update({"provider": WalletProvider.paystack})
    env.db.commit()
    with pytest.raises(PocketError) as exc:
        _pocket(env)
    assert _code(exc) == "POCKETS_NOT_AVAILABLE" and exc.value.status == 403


async def test_flag_off_stops_new_money_but_never_strands_it(env, monkeypatch):
    """Plan 9: switching the flag off stops creation, edits and deposits;
    moving money back and deleting keep working."""
    p = _pocket(env)
    await _svc(env).deposit(env.a, p.id, "800", key="d")
    monkeypatch.setattr(settings, "POCKETS_ENABLED", False)
    with pytest.raises(PocketError) as exc:
        _pocket(env, name="Other")
    assert _code(exc) == "FEATURE_DISABLED"
    with pytest.raises(PocketError):
        await _svc(env).deposit(env.a, p.id, "100", key="d2")
    with pytest.raises(PocketError):
        _svc(env).update(env.a, p.id, name="Renamed")
    await _svc(env).withdraw(env.a, p.id, "300", key="w")
    await _svc(env).close(env.a, p.id)
    assert _wallet(env).pockets_total == Decimal("0.00")


async def test_pocket_moves_never_touch_over_cap_lock(env):
    env.db.query(Wallet).filter_by(user_id=env.a).update(
        {"spend_locked": True, "spend_locked_reason": SpendLockReason.over_cap}
    )
    env.db.commit()
    p = _pocket(env)
    await _svc(env).deposit(env.a, p.id, "1000", key="d")
    await _svc(env).withdraw(env.a, p.id, None, key="w")
    w = _wallet(env)
    assert w.spend_locked is True and w.spend_locked_reason == SpendLockReason.over_cap
    assert w.balance == Decimal("5000.00")


# ── the shortfall rule (Review Focus 4) ──────────────────────────────────────


async def _two_pockets(env):
    svc = _svc(env)
    older = _pocket(env, name="Older")
    env.clock["now"] += timedelta(seconds=1)
    newer = _pocket(env, name="Newer")
    # creation order is what decides; make it explicit for SQLite's timestamps
    env.db.query(SavingsPocket).filter_by(id=newer.id).update(
        {"created_at": older.created_at + timedelta(seconds=5)}
    )
    env.db.commit()
    await svc.deposit(env.a, older.id, "1000", key="o")
    await svc.deposit(env.a, newer.id, "500", key="n")
    return older, newer


async def test_shortfall_takes_newest_pocket_first_and_alerts(env, notices, logs):
    older, newer = await _two_pockets(env)
    # Money that already left at Anchor is mirrored whatever the pockets say.
    WalletService(db=env.db).debit(user_id=env.a, amount=Decimal("4200.00"), forced=FORCED)
    env.db.expire_all()
    w = _wallet(env)
    assert w.balance == Decimal("800.00") and w.pockets_total == Decimal("800.00")
    assert env.db.get(SavingsPocket, newer.id).balance == Decimal("0.00")
    assert env.db.get(SavingsPocket, older.id).balance == Decimal("800.00")
    short = env.db.query(SavingsPocketEntry).filter_by(kind=PocketEntryKind.shortfall.value).all()
    assert sorted((e.pocket_id, e.amount) for e in short) == sorted(
        [(newer.id, Decimal("500.00")), (older.id, Decimal("200.00"))]
    )
    txs = (
        env.db.query(Transaction)
        .filter(Transaction.type == TransactionType.pocket_withdrawal)
        .all()
    )
    assert len(txs) == 2
    for tx in txs:
        assert tx.meta["reason"] == "balance_correction"
        assert tx.meta["cause"] == "anchor_mirror"
        assert "cause=anchor_mirror" in tx.meta["ops_alerts"][0]["detail"]
        assert tx.meta["needs_ops_review"] is True
        assert tx.meta["ops_alerts"][0]["kind"] == "pocket_shortfall"
        assert "Older" not in tx.meta["ops_alerts"][0]["detail"]
        assert "Newer" not in tx.meta["ops_alerts"][0]["detail"]
    assert notices == [(env.a, Decimal("700.00"))]
    assert "ops_alert kind=pocket_shortfall cause=anchor_mirror" in logs.text
    assert "Older" not in logs.text and "Newer" not in logs.text
    assert _available(env) == Decimal("0.00")


async def test_shortfall_after_unrefusable_mirror_debit_inside_caller_transaction(env, notices):
    """The hook runs inside ``debit(commit=False)`` (as the Anchor completion
    paths call it): nothing is told to the user until the caller commits."""
    _o, newer = await _two_pockets(env)
    ws = WalletService(db=env.db)
    ws.debit(user_id=env.a, amount=Decimal("4000.00"), commit=False, forced=FORCED)
    assert notices == []
    env.db.commit()
    assert notices == [(env.a, Decimal("500.00"))]
    assert env.db.get(SavingsPocket, newer.id).balance == Decimal("0.00")


async def test_shortfall_notice_dropped_on_rollback(env, notices):
    await _two_pockets(env)
    WalletService(db=env.db).debit(
        user_id=env.a, amount=Decimal("4000.00"), commit=False, forced=FORCED
    )
    env.db.rollback()
    env.db.commit()
    assert notices == []
    w = _wallet(env)
    assert (w.balance, w.pockets_total) == (Decimal("5000.00"), Decimal("1500.00"))


async def test_two_debits_in_one_transaction_send_one_summed_notice(env, notices):
    """Review finding 5: a bank transfer debits the amount and the stamp duty
    separately; each may run the shortfall rule, but the customer gets one
    notice with the total."""
    _o, _n = await _two_pockets(env)
    ws = WalletService(db=env.db)
    ws.debit(user_id=env.a, amount=Decimal("3700.00"), commit=False, forced=FORCED)  # gap 200
    ws.debit(user_id=env.a, amount=Decimal("300.00"), commit=False, forced=FORCED)  # gap 300 more
    env.db.commit()
    assert notices == [(env.a, Decimal("500.00"))]
    assert env.db.query(SavingsPocketEntry).filter_by(kind="shortfall").count() == 2


async def test_queued_notice_does_not_survive_a_closed_session(env, notices):
    """Review finding 8: ``close()`` fires no ``after_rollback``; the queue
    must still be dropped so a reused session never sends it later."""
    await _two_pockets(env)
    WalletService(db=env.db).debit(
        user_id=env.a, amount=Decimal("4000.00"), commit=False, forced=FORCED
    )
    env.db.close()
    assert pocket_mod._AFTER_COMMIT_KEY not in env.db.info
    env.db.commit()
    assert notices == []


async def test_same_key_race_past_the_lock_answers_as_a_replay(env, monkeypatch):
    """Review finding 2: if the money lock expired, the unique key on the
    entries is the last guard. It fires at the flush inside the move; the
    loser must answer as a replay, never a 500."""
    p = _pocket(env)
    first = await _svc(env).deposit(env.a, p.id, "1000", key="same")
    svc = _svc(env)
    real = svc._replay
    calls = {"n": 0}

    def late(*a, **k):
        calls["n"] += 1
        return None if calls["n"] == 1 else real(*a, **k)  # the loser's early look missed

    monkeypatch.setattr(svc, "_replay", late)
    again = await svc.deposit(env.a, p.id, "1000", key="same")
    assert again.replayed and again.transaction.id == first.transaction.id
    assert _wallet(env).pockets_total == Decimal("1000.00")


async def test_withdraw_from_a_drifted_total_alerts_ops(env, logs):
    """Review finding 3: a total already below the pocket must not be
    clamped quietly; the money still comes back and ops is told."""
    p = _pocket(env)
    await _svc(env).deposit(env.a, p.id, "1000", key="k1")
    env.db.query(Wallet).filter_by(user_id=env.a).update({"pockets_total": Decimal("400.00")})
    env.db.commit()
    res = await _svc(env).withdraw(env.a, p.id, key="k2")
    assert res.moved == Decimal("1000.00")
    assert _wallet(env).pockets_total == Decimal("0.00")
    meta = env.db.get(Transaction, res.transaction.id).meta
    assert meta["needs_ops_review"] is True
    assert [a["kind"] for a in meta["ops_alerts"]] == ["pocket_ledger_drift"]
    assert "kind=pocket_ledger_drift" in logs.text and "Rent" not in logs.text


async def test_no_shortfall_when_pockets_still_covered(env, notices):
    await _two_pockets(env)
    WalletService(db=env.db).debit(user_id=env.a, amount=Decimal("3500.00"), forced=FORCED)
    assert notices == []
    assert _wallet(env).pockets_total == Decimal("1500.00")
    assert env.db.query(SavingsPocketEntry).filter_by(kind="shortfall").count() == 0


def test_shortfall_notice_copy_is_neutral():
    from app.services.notification_service import NotificationEvent, _push_copy

    copy = _push_copy(NotificationEvent.pocket_shortfall, {"amount": "700"})
    assert copy.body == (
        "We moved ₦700 from your pockets back to your balance to cover a balance correction."
    )
    for word in ("interest", "earn", "hold", "review", "-", "–", "—"):
        assert word not in copy.title.lower() + copy.body.lower()


async def test_respect_holds_debit_counts_pockets(env):
    p = _pocket(env)
    await _svc(env).deposit(env.a, p.id, "4500", key="d")
    from app.services.wallet_service import InsufficientBalance

    with pytest.raises(InsufficientBalance):
        WalletService(db=env.db).debit(user_id=env.a, amount=Decimal("500.01"), respect_holds=True)
    WalletService(db=env.db).debit(user_id=env.a, amount=Decimal("500.00"), respect_holds=True)
    assert _wallet(env).pockets_total == Decimal("4500.00")
