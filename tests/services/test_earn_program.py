"""Earn program (C4): weekly tasks, referral milestones, the referral transfer
trigger, the generated cashback copy and the GET /earn view."""

import importlib.util
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.core.config import settings
from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    TransactionStatus,
    TransactionType,
)
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.app_setting import AppSetting
from app.db.models.earning import CashbackRule, Earning
from app.db.models.referral import Referral, ReferralStatus
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services.app_setting_service import AppSettingService
from app.services.bill_service import _maybe_credit_referral
from app.services.earn_program import (
    EarnProgram,
    TaskError,
    cashback_lines,
    earn_view,
    is_transfer_to_someone_else,
    lagos_week,
    naira,
)
from app.services.transaction_service import TransactionService
from app.workers.tasks.earn_tasks import earn_sweep_impl

D = Decimal
ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)  # a Wednesday


@pytest.fixture
def tasks_on(monkeypatch):
    monkeypatch.setattr(settings, "TASKS_ENABLED", True)


@pytest.fixture
def cashback_on(monkeypatch):
    monkeypatch.setattr(settings, "CASHBACK_ENABLED", True)


def _user(db, *, name="Ada Obi", bvn=True, age=timedelta(days=3), referrer=None) -> User:
    u = User(
        id=uuid.uuid4(),
        email=f"p-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name=name,
        password_hash="x",
        is_active=True,
        bvn_bidx=uuid.uuid4().hex if bvn else None,
        referred_by_user_id=referrer.id if referrer else None,
    )
    u.created_at = NOW - age
    db.add(u)
    db.flush()
    db.add(Wallet(id=uuid.uuid4(), user_id=u.id, balance=D("0"), balance_cap=D("500000")))
    db.commit()
    return u


def _setting(db, **kv) -> None:
    for k, v in kv.items():
        db.add(AppSetting(key=k, value=str(v)))
    db.commit()


def _program(db) -> EarnProgram:
    return EarnProgram(db, AppSettingService(db=db, ttl_seconds=0))


def _tx(db, user, type_, amount="5000", meta=None, at=NOW, status=TransactionStatus.success):
    svc = TransactionService(db=db)
    t = svc.create(user_id=user.id, type=type_, amount=D(amount), meta=meta or {})
    if status is not TransactionStatus.pending:
        svc.transition(t, to_status=TransactionStatus.processing, reason="t")
        svc.transition(t, to_status=status, reason="t")
    t.created_at = at
    db.commit()
    return t


def _bank(db, user, name="Chidi Eze", **kw):
    return _tx(db, user, TransactionType.bank_transfer, meta={"account_name": name}, **kw)


def _p2p(db, user, to, **kw):
    t = _tx(db, user, TransactionType.p2p_sent, **kw)
    db.add(
        AnchorBookTransfer(
            id=uuid.uuid4(),
            user_id=user.id,
            counterparty_user_id=to.id,
            transaction_id=t.id,
            direction=BookDirection.transfer,
            purpose=BookPurpose.p2p,
            status=BookStatus.completed,
            amount_kobo=int(t.amount * 100),
            base_reference=f"b-{uuid.uuid4().hex[:10]}",
        )
    )
    db.commit()
    return t


def _referral(db, referrer, referee, status=ReferralStatus.pending) -> Referral:
    r = Referral(
        referrer_user_id=referrer.id,
        referee_user_id=referee.id,
        code_used=referrer.referral_code,
        status=status,
    )
    db.add(r)
    db.commit()
    return r


# ── weeks and copy helpers ───────────────────────────────────────────────


def test_the_lagos_week_turns_at_monday_midnight_lagos():
    sunday_late = datetime(2026, 12, 13, 22, 30, tzinfo=UTC)  # Sun 23:30 Lagos
    monday_early = datetime(2026, 12, 13, 23, 30, tzinfo=UTC)  # Mon 00:30 Lagos
    k1, s1, e1 = lagos_week(sunday_late)
    k2, s2, _ = lagos_week(monday_early)
    assert (k1, k2) == ("2026-W50", "2026-W51")
    assert s1 == datetime(2026, 12, 6, 23, 0, tzinfo=UTC) and e1 == s2


def test_naira_drops_kobo_only_when_whole():
    assert naira(D("15000")) == "₦15,000" and naira(D("17.5")) == "₦17.50"


# ── who counts as someone else ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("account_name", "other"),
    [
        ("CHIDI EZE", True),
        ("ADA OBI", False),
        ("OBI ADA NKECHI", False),  # reordered, with a middle name
        ("ADA EZE", True),  # one shared word is not enough
        ("", False),
    ],
)
def test_a_bank_transfer_to_your_own_name_is_not_someone_else(db_session, account_name, other):
    u = _user(db_session)
    t = _bank(db_session, u, name=account_name)
    assert is_transfer_to_someone_else(db_session, u, t) is other


def test_a_p2p_send_to_another_user_is_someone_else(db_session):
    u, friend = _user(db_session), _user(db_session, name="Bola")
    assert is_transfer_to_someone_else(db_session, u, _p2p(db_session, u, friend))


# ── weekly tasks ─────────────────────────────────────────────────────────


def test_tasks_are_hidden_while_the_flag_is_off(db_session):
    u = _user(db_session)
    assert _program(db_session).tasks(u, NOW) == []
    with pytest.raises(TaskError) as e:
        _program(db_session).claim(u, "first_transfer", NOW)
    assert (e.value.code, e.value.status) == ("EARN_TASKS_OFF", 409)


def test_only_tasks_whose_feature_exists_are_listed(db_session, tasks_on):
    u = _user(db_session)
    tasks = _program(db_session).tasks(u, NOW)
    assert [t["id"] for t in tasks] == ["first_transfer"]
    assert tasks[0] == {
        "id": "first_transfer",
        "title": "Make your first transfer",
        "hint": "Send ₦1,000 or more to someone else this week.",
        "reward": "50.00",
        "state": "start",
    }
    with pytest.raises(TaskError) as e:
        _program(db_session).claim(u, "night_shield", NOW)
    assert (e.value.code, e.value.status) == ("EARN_TASK_NOT_FOUND", 404)


def test_a_transfer_this_week_makes_the_task_claimable_once(db_session, tasks_on):
    u = _user(db_session)
    _bank(db_session, u, at=NOW - timedelta(days=1))
    p = _program(db_session)
    assert p.tasks(u, NOW)[0]["state"] == "claim"
    row = p.claim(u, "first_transfer", NOW)
    assert (row.kind, row.amount, row.status, row.period_key) == (
        "task",
        D("50"),
        "accrued",
        "2026-W50",
    )
    assert p.tasks(u, NOW)[0]["state"] == "claimed"
    with pytest.raises(TaskError) as e:
        p.claim(u, "first_transfer", NOW)
    assert (e.value.code, e.value.status) == ("EARN_TASK_ALREADY_CLAIMED", 409)
    # next week the task resets
    assert p.tasks(u, NOW + timedelta(days=7))[0]["state"] == "start"


def test_a_transfer_to_yourself_or_last_week_does_not_count(db_session, tasks_on):
    u = _user(db_session)
    _bank(db_session, u, name="Ada Obi", at=NOW)
    _bank(db_session, u, at=NOW - timedelta(days=8))
    _bank(db_session, u, at=NOW, status=TransactionStatus.failed)
    _bank(db_session, u, amount="999", at=NOW)  # under the task minimum
    with pytest.raises(TaskError) as e:
        _program(db_session).claim(u, "first_transfer", NOW)
    assert (e.value.code, e.value.status) == ("EARN_TASK_NOT_DONE", 422)


@pytest.mark.parametrize(
    ("kw", "text"),
    [
        ({"bvn": False}, "Verify your BVN to earn task rewards."),
        ({"age": timedelta(hours=3)}, "Task rewards start 24 hours after you open your account."),
    ],
)
def test_an_unverified_or_new_account_sees_the_task_locked(db_session, tasks_on, kw, text):
    u = _user(db_session, **kw)
    _bank(db_session, u, at=NOW)
    t = _program(db_session).tasks(u, NOW)[0]
    assert (t["state"], t["locked_text"]) == ("locked", text)
    with pytest.raises(TaskError) as e:
        _program(db_session).claim(u, "first_transfer", NOW)
    assert (e.value.code, e.value.message) == ("EARN_TASK_NOT_ELIGIBLE", text)
    assert db_session.query(Earning).count() == 0


# ── milestones ───────────────────────────────────────────────────────────


def _friends(db, referrer, n, status=ReferralStatus.credited):
    for _ in range(n):
        _referral(db, referrer, _user(db, name="Friend"), status=status)


def test_there_are_no_bonuses_unless_an_admin_adds_them(db_session, tasks_on):
    r = _user(db_session)
    _friends(db_session, r, 10)
    assert _program(db_session).award_milestones() == 0
    view = _program(db_session).referral_view(r)
    assert [(m["count"], m["reward"], m["bonus"], m["paid"]) for m in view["milestones"]] == [
        (1, "100.00", False, True),
        (3, "300.00", False, True),
        (5, "500.00", False, True),
        (10, "1000.00", False, True),
    ]
    assert view["next_text"] == "All milestones reached"


def test_milestone_bonuses_are_paid_once_each(db_session, tasks_on):
    _setting(db_session, EARN_REFERRAL_MILESTONES="3:3000,5:5000,10:15000")
    r = _user(db_session)
    _friends(db_session, r, 4)
    _friends(db_session, r, 1, status=ReferralStatus.referee_cap_pending)
    _friends(db_session, r, 3, status=ReferralStatus.pending)  # not qualified yet
    p = _program(db_session)
    assert p.award_milestones() == 2
    assert p.award_milestones() == 0
    rows = db_session.query(Earning).filter(Earning.user_id == r.id).all()
    assert sorted((e.source_reference, e.amount, e.kind) for e in rows) == [
        ("referrals:3", D("3000"), "milestone"),
        ("referrals:5", D("5000"), "milestone"),
    ]


def test_a_bonus_is_not_paid_to_someone_who_had_already_passed_it(db_session, tasks_on):
    """Adding a bonus, or moving one from 3 to 4 friends, must not pay it to
    everyone already there."""
    early, late = _user(db_session, name="Early"), _user(db_session, name="Late")
    _friends(db_session, early, 4)
    _friends(db_session, late, 3)
    start = int((datetime.now(UTC) + timedelta(seconds=1)).timestamp())
    _setting(
        db_session,
        EARN_REFERRAL_MILESTONES="4:300",
        EARN_REFERRAL_MILESTONES_SINCE=f"4={start}",
    )
    referral = _referral(db_session, late, _user(db_session, name="Friend"))
    referral.status = ReferralStatus.credited
    referral.attributed_at = datetime.now(UTC) + timedelta(seconds=5)
    db_session.commit()
    p = _program(db_session)
    assert p.award_milestones() == 1
    assert [e.user_id for e in db_session.query(Earning).all()] == [late.id]
    # the strip does not promise early a bonus that will never arrive
    theirs = p.referral_view(early)["milestones"]
    assert [m["count"] for m in theirs] == [1, 3, 5, 10]
    assert not any(m["bonus"] for m in theirs)
    mine = next(m for m in p.referral_view(late)["milestones"] if m["count"] == 4)
    assert (mine["bonus"], mine["paid"]) == (True, True)


def test_referrals_before_the_milestone_start_date_do_not_count(db_session, tasks_on):
    _setting(db_session, EARN_REFERRAL_MILESTONES="3:500")
    r = _user(db_session)
    _friends(db_session, r, 3)
    _setting(db_session, EARN_MILESTONES_FROM="2099-01-01")
    assert _program(db_session).award_milestones() == 0
    assert _program(db_session).referral_view(r)["joined"] == 0


def test_milestones_wait_for_the_tasks_flag(db_session):
    _setting(db_session, EARN_REFERRAL_MILESTONES="3:500")
    r = _user(db_session)
    _friends(db_session, r, 3)
    assert _program(db_session).award_milestones() == 0


def test_the_referral_strip_and_rules_come_from_the_settings(db_session, tasks_on):
    _setting(db_session, EARN_REFERRAL_MILESTONES="5:500,10:2000")
    r = _user(db_session)
    _friends(db_session, r, 3)
    _friends(db_session, r, 1, status=ReferralStatus.pending)
    view = _program(db_session).referral_view(r)
    assert (view["invited"], view["joined"], view["per_friend"]) == (4, 3, "100.00")
    assert [(m["count"], m["reached"]) for m in view["milestones"]] == [
        (1, True),
        (3, True),
        (5, False),
        (10, False),
    ]
    assert [m["reward"] for m in view["milestones"]] == ["100.00", "300.00", "1000.00", "3500.00"]
    assert view["next_text"] == (
        "2 more friends to earn another ₦700, including a ₦500 one off bonus"
    )
    assert view["rules"][0] == (
        "You get ₦100 for each friend who signs up with your code and pays a bill of "
        "₦1,000 or more."
    )
    assert view["rules"][2] == (
        "One off bonus on top: ₦500 when 5 friends qualify and ₦2,000 when 10 friends "
        "qualify. Bonuses go into Earn. You do not get one you had already passed when "
        "it started."
    )
    _setting(db_session, REFERRAL_TRIGGER="transfer")
    view = _program(db_session).referral_view(r)
    assert view["rules"][0] == (
        "You get ₦100 for each friend who signs up with your code and sends ₦5,000 or more "
        "to someone other than you within 30 days."
    )
    assert view["rules"][2] == "Rewards for a transfer arrive about 24 hours after it."


# ── referral transfer trigger ────────────────────────────────────────────


def _referral_settings(db, trigger):
    _setting(
        db,
        REFERRAL_ENABLED="true",
        REFERRAL_REWARD_REFERRER_NAIRA="100",
        REFERRAL_REWARD_REFEREE_NAIRA="50",
        REFERRAL_DAILY_CAP="5",
        REFERRAL_LIFETIME_CAP_NAIRA="50000",
        REFERRAL_MIN_TX_AMOUNT_NAIRA="1000",
        REFERRAL_TRIGGER=trigger,
    )


def _pair(db, *, friend_name="Tunde Bakare", friend_bvn=True, days=3):
    """A referrer and a friend who signed up ``days`` ago (real time)."""
    referrer = _user(db, name="Ngozi Okafor")
    friend = _user(db, name=friend_name, referrer=referrer, bvn=friend_bvn)
    friend.created_at = datetime.now(UTC) - timedelta(days=days)
    db.commit()
    return referrer, friend, _referral(db, referrer, friend)


SETTLED = timedelta(days=2)


def test_a_settled_transfer_of_5000_to_someone_else_credits_the_referral(db_session):
    _referral_settings(db_session, "transfer")
    referrer, friend, ref = _pair(db_session)
    when = datetime.now(UTC) - SETTLED
    _bank(db_session, friend, name="Tunde Bakare", amount="9000", at=when)  # own account
    _bank(db_session, friend, amount="4000", at=when)  # too small
    _bank(
        db_session, friend, amount="6000", at=datetime.now(UTC) - timedelta(hours=1)
    )  # not settled
    assert _program(db_session).credit_transfer_referrals() == 0
    good = _bank(db_session, friend, amount="5000", at=when)
    assert _program(db_session).credit_transfer_referrals() == 1
    db_session.expire_all()
    ref = db_session.get(Referral, ref.id)
    assert ref.status is ReferralStatus.credited and ref.qualifying_tx_id == good.id
    assert _program(db_session).credit_transfer_referrals() == 0


def test_money_sent_back_to_the_referrer_does_not_qualify(db_session):
    _referral_settings(db_session, "transfer")
    referrer, friend, ref = _pair(db_session)
    when = datetime.now(UTC) - SETTLED
    _p2p(db_session, friend, referrer, amount="5000", at=when)
    _bank(db_session, friend, name="OKAFOR NGOZI A", amount="5000", at=when)
    assert _program(db_session).credit_transfer_referrals() == 0
    db_session.expire_all()
    assert db_session.get(Referral, ref.id).status is ReferralStatus.pending


def test_a_friend_without_a_verified_bvn_does_not_qualify(db_session):
    _referral_settings(db_session, "transfer")
    _referrer, friend, _ref = _pair(db_session, friend_bvn=False)
    _bank(db_session, friend, amount="5000", at=datetime.now(UTC) - SETTLED)
    assert _program(db_session).credit_transfer_referrals() == 0


def test_a_transfer_after_the_window_does_not_qualify(db_session):
    _referral_settings(db_session, "transfer")
    _referrer, friend, _ref = _pair(db_session, days=33)
    _bank(db_session, friend, at=friend.created_at + timedelta(days=31))
    assert _program(db_session).credit_transfer_referrals() == 0


def test_the_bill_trigger_ignores_transfers_and_the_transfer_trigger_ignores_bills(db_session):
    _referral_settings(db_session, "bill")
    referrer = _user(db_session)
    friend = _user(db_session, referrer=referrer)
    ref = _referral(db_session, referrer, friend)
    _bank(db_session, friend, amount="9000")
    assert _program(db_session).credit_transfer_referrals() == 0
    db_session.query(AppSetting).filter(AppSetting.key == "REFERRAL_TRIGGER").update(
        {"value": "transfer"}
    )
    db_session.commit()
    bill = _tx(db_session, friend, TransactionType.airtime, amount="2000")
    _maybe_credit_referral(db=db_session, tx=bill, amount=D("2000"))
    db_session.expire_all()
    assert db_session.get(Referral, ref.id).status is ReferralStatus.pending


def test_the_sweep_runs_the_c4_steps(db_session, tasks_on):
    _setting(db_session, EARN_REFERRAL_MILESTONES="3:500")
    r = _user(db_session)
    _friends(db_session, r, 3)
    report = earn_sweep_impl(db=db_session)
    assert report["milestones"] == 1 and report["referrals_credited"] == 0


# ── cashback copy and the screen ─────────────────────────────────────────


def _seed_rules(db) -> None:
    path = ROOT / "alembic" / "versions" / "202612210001_cashback_rules_earnings.py"
    spec = importlib.util.spec_from_file_location("_mig", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for key, mode, rate, mn, group, daily, monthly, enabled in mod._SEED:
        db.add(
            CashbackRule(
                service_key=key,
                mode=mode,
                rate=D(rate),
                min_amount=D(mn),
                cap_group=group,
                daily_cap=D(daily) if daily else None,
                monthly_cap=D(monthly) if monthly else None,
                max_commission_share=D("0.5"),
                enabled=enabled,
            )
        )
    db.commit()


def test_cashback_lines_are_generated_from_the_seeded_rules(db_session, cashback_on):
    _seed_rules(db_session)
    assert [line["text"] for line in cashback_lines(db_session)] == [
        "Airtime and data: up to 2% of what you pay, up to ₦200 a day.",
        "Electricity: up to ₦50 on each token of ₦5,000 or more.",
        "Cable TV: up to 1% on each renewal.",
        "Paid into Earn when the payment succeeds. Removed if it is reversed or refunded.",
    ]


def test_no_cashback_lines_while_cashback_is_off(db_session):
    _seed_rules(db_session)
    assert cashback_lines(db_session) == []


def test_the_earn_view_carries_pot_referral_and_tasks(db_session, tasks_on, cashback_on):
    _seed_rules(db_session)
    u = _user(db_session)
    db_session.add(
        Earning(
            user_id=u.id,
            kind="cashback",
            amount=D("12.5"),
            status="accrued",
            source_reference="x1",
            period_key="",
        )
    )
    db_session.commit()
    view = earn_view(db_session, u, NOW)
    assert view["totals"] == {
        "cashback": "12.50",
        "referral": "0.00",
        "bonus": "0.00",
        "total": "12.50",
    }
    assert view["can_move"] is True and view["tasks_progress"] == "0/1"
    assert (view["week"], view["tasks_reset_at"]) == ("2026-W50", "2026-12-13T23:00:00Z")
    assert view["referral"]["code"] == u.referral_code and len(view["cashback_lines"]) == 4


def test_the_task_reward_and_minimum_follow_the_settings(db_session, tasks_on):
    _setting(
        db_session,
        EARN_TASK_FIRST_TRANSFER_REWARD_NAIRA="75",
        EARN_TASK_MIN_TRANSFER_NAIRA="2000",
    )
    u = _user(db_session)
    _bank(db_session, u, amount="1500")
    program = _program(db_session)
    [task] = program.tasks(u, NOW)
    assert (task["reward"], task["state"]) == ("75.00", "start")
    assert task["hint"] == "Send ₦2,000 or more to someone else this week."
    _bank(db_session, u, amount="2000")
    assert program.claim(u, "first_transfer", NOW).amount == D("75")


def test_a_switched_off_task_cannot_be_claimed(db_session, tasks_on):
    _setting(db_session, EARN_TASK_FIRST_TRANSFER_ENABLED="false")
    u = _user(db_session)
    _bank(db_session, u)
    assert _program(db_session).tasks(u, NOW) == []
    with pytest.raises(TaskError) as err:
        _program(db_session).claim(u, "first_transfer", NOW)
    assert err.value.code == "EARN_TASK_NOT_FOUND"
