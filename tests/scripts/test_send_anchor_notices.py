"""scripts/send_anchor_notices.py: dry run by default, counts only, once per user."""

import itertools
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.models._enums import (
    MigrationStatus,
    TransactionStatus,
    TransactionType,
    VirtualAccountStatus,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_notice_send import AnchorNoticeSend
from app.db.models.anchor_wallet_migration import AnchorWalletMigration
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.virtual_account import VirtualAccount
from app.db.models.wallet import Wallet
from app.services.notification_service import NotificationEvent
from scripts import send_anchor_notices as script

NOW = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)


_numbers = itertools.count(1)

def _user(db, *, balance="0.00", provider=WalletProvider.paystack, bvn=False, dva=None, anchor=False):
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Obi",
        password_hash="x",
        kyc_level=KycLevel.tier_1,
        bvn_bidx=uuid4().hex if bvn else None,
    )
    db.add(u)
    db.commit()
    db.add(Wallet(user_id=u.id, balance=Decimal(balance), provider=provider))
    if dva is not None:
        db.add(
            VirtualAccount(
                user_id=u.id,
                paystack_customer_code=f"CUS_{uuid4().hex[:6]}",
                dedicated_account_id=f"dva_{uuid4().hex[:6]}",
                account_number=f"90{uuid4().int % 10**8:08d}",
                status=dva,
            )
        )
    if anchor:
        db.add(
            AnchorAccount(
                user_id=u.id,
                status=AnchorAccountStatus.active,
                deposit_account_id=f"dep-{uuid4().hex[:8]}",
                account_number=f"55{next(_numbers):08d}",  # placeholders, unique per user
                bank_name="providus bank",
            )
        )
    db.commit()
    return u


def _dva_credit(db, user, days_ago):
    db.add(
        Transaction(
            user_id=user.id,
            reference=f"ref-{uuid4().hex[:10]}",
            type=TransactionType.wallet_funding,
            status=TransactionStatus.success,
            amount=Decimal("100.00"),
            fee=Decimal("0.00"),
            meta={"funding_channel": "dedicated_nuban"},
            created_at=NOW - timedelta(days=days_ago),
        )
    )
    db.commit()


@pytest.fixture
def env(db_session):
    sent: list[dict] = []
    sleeps: list[float] = []
    lines: list[str] = []
    return SimpleNamespace(
        db=db_session,
        sent=sent,
        sleeps=sleeps,
        lines=lines,
        send=lambda **kw: sent.append(kw),
        sleep=sleeps.append,
    )


def _run(env, kind, **kw):
    env.lines.clear()
    code = script.run(
        env.db,
        kind,
        send=kw.pop("send", env.send),
        sleep=env.sleep,
        out=env.lines.append,
        now=kw.pop("now", NOW),
        **{"apply": False, "pause_seconds": 2.0, **kw},
    )
    return code, dict(ln.split("=", 1) for ln in env.lines if "=" in ln)


def _recipients(env):
    return {c["user_id"] for c in env.sent}


def test_dry_run_is_default_writes_nothing_and_prints_counts_only(env):
    u = _user(env.db, balance="1500.00")
    code, out = _run(env, "switch")
    assert code == 0 and env.lines[0] == "DRY RUN"
    assert out["candidates"] == "1" and out["eligible"] == "1" and out["already_sent"] == "0"
    assert env.sent == [] and env.sleeps == []
    assert env.db.query(AnchorNoticeSend).count() == 0
    text = "\n".join(env.lines)
    assert str(u.id) not in text and u.email not in text and "1500" not in text


def test_bvn_needed_only_to_unverified_with_balance_or_dva(env):
    with_balance = _user(env.db, balance="1500.00")
    dva_only = _user(env.db, dva=VirtualAccountStatus.active)
    # none of these should get it:
    _user(env.db)  # unverified, nothing to lose
    _user(env.db, balance="900.00", bvn=True)  # has a BVN: the in-app banner is enough
    _user(env.db, balance="900.00", provider=WalletProvider.anchor)  # already moved
    _user(env.db, dva=VirtualAccountStatus.deactivated)  # no live DVA, no balance
    code, out = _run(env, "switch", apply=True)
    assert code == 0 and out["sent"] == "2" and out["failed"] == "0"
    assert _recipients(env) == {str(with_balance.id), str(dva_only.id)}
    by_user = {c["user_id"]: c for c in env.sent}
    assert all(c["event"] is NotificationEvent.anchor_bvn_needed for c in env.sent)
    assert by_user[str(with_balance.id)]["context"]["amount"] == "1,500.00"
    assert by_user[str(dva_only.id)]["context"]["amount"] is None  # never "₦0.00 is safe"


def test_rerun_never_resends_and_the_db_enforces_it(env):
    u = _user(env.db, balance="10.00")
    _run(env, "switch", apply=True)
    _, out = _run(env, "switch", apply=True)
    assert len(env.sent) == 1
    assert out["eligible"] == "0" and out["already_sent"] == "1" and out["sent"] == "0"
    env.db.add(AnchorNoticeSend(user_id=u.id, kind="switch", period=""))
    with pytest.raises(IntegrityError):
        env.db.commit()
    env.db.rollback()


def test_batches_pause_between_them(env):
    for _ in range(5):
        _user(env.db, balance="10.00")
    _, out = _run(env, "switch", apply=True, batch=2, pause_seconds=2.0)
    assert out["sent"] == "5"
    assert env.sleeps == [2.0, 2.0]  # three batches, a pause before the 2nd and 3rd
    env.sleeps.clear()
    _run(env, "switch", apply=True, batch=2, pause_seconds=2.0)
    assert env.sleeps == []  # nothing left to send, nothing to wait for


def test_failed_enqueue_releases_the_claim_so_a_rerun_retries(env):
    _user(env.db, balance="10.00")

    def down(**_kw):
        raise RuntimeError("broker down")

    _, out = _run(env, "switch", apply=True, send=down)
    assert out["sent"] == "0" and out["failed"] == "1"
    assert env.db.query(AnchorNoticeSend).count() == 0
    _, out = _run(env, "switch", apply=True)
    assert out["sent"] == "1"


def test_frozen_reminder_is_monthly_and_stops_after_verification(env):
    a = _user(env.db, balance="2500.00")
    b = _user(env.db, balance="700.00")
    _user(env.db, balance="0.00")  # nothing to remind about
    _, out = _run(env, "frozen_reminder", apply=True, now=NOW)
    assert out["sent"] == "2" and len(env.sent) == 2
    assert {c["context"]["amount"] for c in env.sent} == {"2,500.00", "700.00"}
    assert all(c["event"] is NotificationEvent.frozen_balance_reminder for c in env.sent)

    _, out = _run(env, "frozen_reminder", apply=True, now=NOW + timedelta(days=10))
    assert out["sent"] == "0" and len(env.sent) == 2  # same calendar month

    b.bvn_bidx = uuid4().hex  # b verified: the reminders stop
    env.db.commit()
    _, out = _run(env, "frozen_reminder", apply=True, now=NOW + timedelta(days=40))
    assert out["sent"] == "1" and len(env.sent) == 3
    assert env.sent[-1]["user_id"] == str(a.id)
    periods = {r.period for r in env.db.query(AnchorNoticeSend).filter_by(kind="frozen_reminder")}
    assert periods == {"2027-01", "2027-02"}


def test_dva_reminder_needs_a_window_end(env):
    _user(env.db, dva=VirtualAccountStatus.active, anchor=True)
    code, _ = _run(env, "dva_reminder", apply=True)
    assert code == script.EXIT_BAD_ARGS and env.sent == []
    assert any(ln.startswith("REFUSED") for ln in env.lines)


def test_dva_reminder_audience_and_copy_inputs(env):
    live = _user(env.db, dva=VirtualAccountStatus.active, anchor=True)
    recent = _user(env.db, dva=VirtualAccountStatus.deactivated, anchor=True)
    _dva_credit(env.db, recent, days_ago=30)
    stale = _user(env.db, dva=VirtualAccountStatus.deactivated, anchor=True)
    _dva_credit(env.db, stale, days_ago=120)  # outside the 90 day window
    no_new_number = _user(env.db, dva=VirtualAccountStatus.active)  # no Anchor account yet
    _, out = _run(env, "dva_reminder", apply=True, window_end=date(2027, 1, 12))
    assert out["sent"] == "2" and out["skipped_no_new_account"] == "1"
    assert _recipients(env) == {str(live.id), str(recent.id)}
    assert str(stale.id) not in _recipients(env)
    assert str(no_new_number.id) not in _recipients(env)
    ctx = env.sent[0]["context"]
    first = live if env.sent[0]["user_id"] == str(live.id) else recent
    assert ctx == {
        "date": "12 January 2027",
        "bank_name": "Providus Bank",
        "account_number": first.anchor_account.account_number,
    }
    assert env.sent[0]["event"] is NotificationEvent.dva_retiring_reminder


def test_moved_backfill_sends_to_unnotified_completed_once(env, monkeypatch):
    from app.workers.tasks import notification_tasks

    calls: list[dict] = []
    monkeypatch.setattr(notification_tasks, "dispatch_delay", lambda **kw: calls.append(kw))
    done = _user(env.db, provider=WalletProvider.anchor, anchor=True)
    staged = _user(env.db, provider=WalletProvider.anchor, anchor=True)
    already = _user(env.db, provider=WalletProvider.anchor, anchor=True)
    env.db.add_all(
        [
            AnchorWalletMigration(user_id=done.id, amount_kobo=0, status=MigrationStatus.completed),
            AnchorWalletMigration(user_id=staged.id, amount_kobo=5, status=MigrationStatus.staged),
            AnchorWalletMigration(
                user_id=already.id,
                amount_kobo=0,
                status=MigrationStatus.completed,
                notified_at=NOW,
            ),
        ]
    )
    env.db.commit()
    _, out = _run(env, "moved_backfill")  # dry run
    assert out["eligible"] == "1" and calls == []
    _, out = _run(env, "moved_backfill", apply=True)
    assert out["sent"] == "1" and len(calls) == 1
    assert calls[0]["user_id"] == str(done.id)
    assert calls[0]["event"] is NotificationEvent.anchor_account_moved
    _, out = _run(env, "moved_backfill", apply=True)
    assert out["eligible"] == "0" and len(calls) == 1


def test_user_filter_limits_the_run_to_one_user(env):
    mine = _user(env.db, balance="1500.00")
    other = _user(env.db, balance="900.00")
    _, out = _run(env, "switch", user_id=mine.id)  # dry run
    assert out["scope"] == "one_user" and out["candidates"] == "1" and out["eligible"] == "1"
    assert env.sent == []
    _, out = _run(env, "switch", apply=True, user_id=mine.id)
    assert out["sent"] == "1"
    assert _recipients(env) == {str(mine.id)}
    assert str(other.id) not in "\n".join(env.lines)
    # the other user is still waiting: a full run reaches only them
    _, out = _run(env, "switch", apply=True)
    assert out["already_sent"] == "1" and out["sent"] == "1"
    assert _recipients(env) == {str(mine.id), str(other.id)}


def test_user_filter_keeps_the_once_per_user_rule(env):
    u = _user(env.db, balance="1500.00")
    _run(env, "switch", apply=True, user_id=u.id)
    _, out = _run(env, "switch", apply=True, user_id=u.id)
    assert out["already_sent"] == "1" and out["eligible"] == "0" and out["sent"] == "0"
    assert len(env.sent) == 1


def test_user_filter_on_an_ineligible_user_sends_nothing(env):
    eligible = _user(env.db, balance="1500.00")
    nothing_to_lose = _user(env.db)
    _, out = _run(env, "switch", apply=True, user_id=nothing_to_lose.id)
    assert out["candidates"] == "0" and out["eligible"] == "0" and out["sent"] == "0"
    assert env.sent == []
    assert str(eligible.id) not in _recipients(env)


def test_user_filter_unknown_user_is_an_empty_run(env):
    _user(env.db, balance="1500.00")
    _, out = _run(env, "switch", apply=True, user_id=uuid4())
    assert out["eligible"] == "0" and out["sent"] == "0" and env.sent == []


def test_default_run_prints_no_scope_line(env):
    _user(env.db, balance="1500.00")
    _run(env, "switch")
    assert not any(ln.startswith("scope=") for ln in env.lines)


def test_user_filter_applies_to_dva_reminder_and_frozen_reminder(env):
    a = _user(env.db, dva=VirtualAccountStatus.active, anchor=True)
    _user(env.db, dva=VirtualAccountStatus.active, anchor=True)
    _, out = _run(env, "dva_reminder", apply=True, window_end=date(2027, 1, 12), user_id=a.id)
    assert out["sent"] == "1" and _recipients(env) == {str(a.id)}
    env.sent.clear()
    f = _user(env.db, balance="400.00")
    _user(env.db, balance="400.00")
    _, out = _run(env, "frozen_reminder", apply=True, user_id=f.id)
    assert out["sent"] == "1" and _recipients(env) == {str(f.id)}


def test_user_filter_applies_to_moved_backfill(env, monkeypatch):
    from app.workers.tasks import notification_tasks

    calls: list[dict] = []
    monkeypatch.setattr(notification_tasks, "dispatch_delay", lambda **kw: calls.append(kw))
    one = _user(env.db, provider=WalletProvider.anchor, anchor=True)
    two = _user(env.db, provider=WalletProvider.anchor, anchor=True)
    env.db.add_all(
        [
            AnchorWalletMigration(user_id=one.id, amount_kobo=0, status=MigrationStatus.completed),
            AnchorWalletMigration(user_id=two.id, amount_kobo=0, status=MigrationStatus.completed),
        ]
    )
    env.db.commit()
    _, out = _run(env, "moved_backfill", user_id=one.id)  # dry run
    assert out["scope"] == "one_user" and out["eligible"] == "1" and calls == []
    _, out = _run(env, "moved_backfill", apply=True, user_id=one.id)
    assert out["sent"] == "1" and [c["user_id"] for c in calls] == [str(one.id)]


def test_cli_rejects_a_malformed_user_id(capsys):
    with pytest.raises(SystemExit) as exc:
        script.main(["switch", "--user-id", "not-a-uuid"])
    assert exc.value.code == 2
    assert "use a user UUID" in capsys.readouterr().err


def test_unknown_kind_is_refused(env):
    code, _ = _run(env, "nonsense")
    assert code == script.EXIT_BAD_ARGS


# ── app_update (finding h): warn old builds before the minimum is raised ─────

TARGET = 11
RAISE = date(2027, 1, 14)  # 9 days after NOW


def _seen(db, user, *, build, days_ago=1, platform="ios"):
    user.last_seen_app_build = build
    user.last_seen_app_platform = platform if build is not None else None
    user.last_seen_at = NOW - timedelta(days=days_ago)
    db.commit()
    return user


def _notice(env, **kw):
    return _run(env, "app_update", target_build=TARGET, raise_date=RAISE, **kw)


def test_app_update_audience_is_active_users_on_old_or_unknown_builds(env):
    pre_r1 = _seen(env.db, _user(env.db), build=None)
    below = _seen(env.db, _user(env.db), build=10)
    _seen(env.db, _user(env.db), build=11)  # already on R1
    _seen(env.db, _user(env.db), build=12)
    _seen(env.db, _user(env.db), build=None, days_ago=31)  # not active
    _user(env.db)  # never seen since recording began
    gone = _seen(env.db, _user(env.db), build=None)
    gone.deleted_at = NOW - timedelta(days=1)
    off = _seen(env.db, _user(env.db), build=None)
    off.is_active = False
    env.db.commit()
    _, out = _notice(env, apply=True)
    assert out["candidates"] == "2" and out["sent"] == "2"
    assert _recipients(env) == {str(pre_r1.id), str(below.id)}


def test_app_update_payload_and_dry_run_prints_counts_only(env):
    u = _seen(env.db, _user(env.db), build=None)
    _, out = _notice(env)  # dry run
    assert env.lines[0] == "DRY RUN" and out["eligible"] == "1" and env.sent == []
    text = "\n".join(env.lines)
    assert str(u.id) not in text and u.email not in text
    _notice(env, apply=True)
    (call,) = env.sent
    assert call["event"] is NotificationEvent.app_update_required
    assert call["user_email"] == u.email
    assert call["context"] == {"date": "14 January 2027", "reminder": False}


def test_app_update_is_one_time_per_user(env):
    _seen(env.db, _user(env.db), build=None)
    _notice(env, apply=True)
    _, out = _notice(env, apply=True)
    assert out["already_sent"] == "1" and out["eligible"] == "0" and out["sent"] == "0"
    assert len(env.sent) == 1


def test_app_update_reminder_is_its_own_period_and_also_one_time(env):
    u = _seen(env.db, _user(env.db), build=None)
    _notice(env, apply=True)
    _, out = _notice(env, apply=True, reminder=True)
    assert out["sent"] == "1"
    assert env.sent[-1]["context"]["reminder"] is True
    _, out = _notice(env, apply=True, reminder=True)
    assert out["sent"] == "0" and out["already_sent"] == "1"
    kinds = {(r.kind, r.period) for r in env.db.query(AnchorNoticeSend).filter_by(user_id=u.id)}
    assert kinds == {("app_update", "first"), ("app_update", "reminder")}


def test_app_update_reminder_skips_users_who_updated_since(env):
    u = _seen(env.db, _user(env.db), build=None)
    _notice(env, apply=True)
    _seen(env.db, u, build=11)  # opened R1 after the first notice
    _, out = _notice(env, apply=True, reminder=True)
    assert out["eligible"] == "0" and out["sent"] == "0" and len(env.sent) == 1


def test_app_update_needs_target_build_and_raise_date(env):
    _seen(env.db, _user(env.db), build=None)
    code, _ = _run(env, "app_update", raise_date=RAISE)
    assert code == script.EXIT_BAD_ARGS and "--target-build" in env.lines[0]
    code, _ = _run(env, "app_update", target_build=TARGET)
    assert code == script.EXIT_BAD_ARGS and "--raise-date" in env.lines[0]
    code, _ = _run(env, "app_update", target_build=0, raise_date=RAISE)
    assert code == script.EXIT_BAD_ARGS
    assert env.sent == []


def test_app_update_first_notice_needs_at_least_seven_days_lead(env):
    _seen(env.db, _user(env.db), build=None)
    for days in (-1, 0, 1, 6):
        code, _ = _run(
            env,
            "app_update",
            target_build=TARGET,
            raise_date=NOW.date() + timedelta(days=days),
            apply=True,
        )
        assert code == script.EXIT_BAD_ARGS, days
        assert "at least 7 days" in env.lines[0]
    assert env.sent == []
    code, _ = _run(
        env, "app_update", target_build=TARGET, raise_date=NOW.date() + timedelta(days=7)
    )
    assert code == script.EXIT_OK


def test_app_update_reminder_only_needs_a_future_date(env):
    _seen(env.db, _user(env.db), build=None)
    for days in (-1, 0):
        code, _ = _run(
            env,
            "app_update",
            target_build=TARGET,
            raise_date=NOW.date() + timedelta(days=days),
            reminder=True,
        )
        assert code == script.EXIT_BAD_ARGS, days
        assert "future" in env.lines[0]
    code, _ = _run(
        env,
        "app_update",
        target_build=TARGET,
        raise_date=NOW.date() + timedelta(days=3),
        reminder=True,
    )
    assert code == script.EXIT_OK


def test_app_update_user_filter_and_batch_pauses(env):
    mine = _seen(env.db, _user(env.db), build=None)
    for _ in range(4):
        _seen(env.db, _user(env.db), build=None)
    _, out = _notice(env, apply=True, user_id=mine.id)
    assert out["scope"] == "one_user" and out["sent"] == "1"
    assert _recipients(env) == {str(mine.id)}
    _, out = _notice(env, apply=True, batch=2, pause_seconds=2.0)
    assert out["sent"] == "4" and env.sleeps == [2.0]


def test_app_update_failed_enqueue_releases_the_claim(env):
    _seen(env.db, _user(env.db), build=None)

    def down(**_kw):
        raise RuntimeError("broker down")

    _, out = _notice(env, apply=True, send=down)
    assert out["failed"] == "1" and env.db.query(AnchorNoticeSend).count() == 0
    _, out = _notice(env, apply=True)
    assert out["sent"] == "1"


def test_cli_app_update_rejects_a_bad_raise_date(capsys):
    with pytest.raises(SystemExit) as exc:
        script.main(["app_update", "--target-build", "11", "--raise-date", "soon"])
    assert exc.value.code == 2
    assert "use YYYY-MM-DD" in capsys.readouterr().err
