"""BroadcastSender: who is reached, what they get, and what stops a send."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.db.models._enums import UserAccessState
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.broadcast import Broadcast, BroadcastRecipient
from app.db.models.inbox_notification import InboxNotification
from app.db.models.notification_preference import NotificationPreference
from app.db.models.push_token import PushToken
from app.db.models.user import KycLevel, User
from app.integrations.push.fake import FakePushClient
from app.integrations.push.fcm import DeadFCMToken, PushTemporaryFailure
from app.services.broadcast_audience import reach
from app.services.broadcast_sender import MAX_ATTEMPTS, BroadcastSender
from app.services.broadcast_service import BroadcastService

NOON = datetime(2026, 12, 14, 11, 0, tzinfo=UTC)  # 12:00 in Lagos


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()
    yield session
    session.close()
    engine.dispose()


class ScriptedPush(FakePushClient):
    """Raises per token, from a {token: exception} map."""

    def __init__(self, errors=None):
        super().__init__()
        self.errors = errors or {}

    async def send(self, **kwargs):
        error = self.errors.get(kwargs.get("fcm_token"))
        if error is not None:
            raise error
        await super().send(**kwargs)


_n = 0


def make_user(db, name, *, tokens=1, prefs=None, **fields):
    global _n
    _n += 1
    user = User(
        email=f"{name}{_n}@example.com",
        phone=f"+23480000{_n:05d}",
        full_name=name,
        password_hash="x",
        kyc_level=KycLevel.tier_0,
        **fields,
    )
    db.add(user)
    db.flush()
    if prefs is not None:
        db.add(NotificationPreference(user_id=user.id, **prefs))
    for i in range(tokens):
        db.add(PushToken(user_id=user.id, fcm_token=f"{name}-{i}", platform="android"))
    db.commit()
    return user


def make_broadcast(db, type_="announcement", *, status="scheduled", **fields):
    admin = db.query(AdminUser).first()
    if admin is None:
        admin = AdminUser(
            email="boss@example.com", password_hash="x", full_name="Boss", role=AdminRole.superadmin
        )
        db.add(admin)
        db.flush()
    b = Broadcast(
        type=type_,
        title="New cards",
        body="Virtual cards are here.",
        destination="cards",
        status=status,
        created_by=admin.id,
        **fields,
    )
    db.add(b)
    db.commit()
    return b


def run(db, push, now=NOON, **kwargs):
    sender = BroadcastSender(db, push, clock=lambda: now, **kwargs)
    return asyncio.run(sender.run())


def statuses(db, broadcast):
    rows = db.query(BroadcastRecipient).filter_by(broadcast_id=broadcast.id).all()
    return {db.get(User, r.user_id).full_name: r.status for r in rows}


def inbox_names(db):
    return sorted(db.get(User, r.user_id).full_name for r in db.query(InboxNotification).all())


def test_announcement_reaches_everyone_eligible_and_honours_the_switch(db):
    make_user(db, "ada", tokens=2)
    make_user(db, "quiet", prefs={"announcements": False})
    make_user(db, "nodevice", tokens=0)
    make_user(db, "restricted", access_state=UserAccessState.restricted)
    for name, fields in {
        "suspended": {"access_state": UserAccessState.suspended},
        "closed": {"access_state": UserAccessState.closed},
        "deleting": {"deleted_at": NOON},
        "anon": {"anonymized_at": NOON},
        "inactive": {"is_active": False},
    }.items():
        make_user(db, name, **fields)
    b = make_broadcast(db)
    push = ScriptedPush()

    run(db, push)

    assert statuses(db, b) == {
        "ada": "sent",
        "quiet": "push_off",
        "nodevice": "no_device",
        "restricted": "sent",
    }
    assert inbox_names(db) == ["ada", "nodevice", "quiet", "restricted"]
    assert sorted(p.fcm_token for p in push.sent) == ["ada-0", "ada-1", "restricted-0"]
    assert push.sent[0].data == {
        "event": "announcement",
        "reference": str(b.id),
        "destination": "cards",
    }
    row = db.query(InboxNotification).first()
    assert (row.event, row.reference, row.destination) == ("announcement", str(b.id), "cards")
    db.refresh(b)
    assert b.status == "sent" and b.completed_at is not None


def test_a_second_run_sends_nothing_again(db):
    make_user(db, "ada")
    b = make_broadcast(db)
    push = ScriptedPush()
    run(db, push)
    run(db, push)
    assert len(push.sent) == 1
    assert db.query(InboxNotification).count() == 1
    db.refresh(b)
    assert b.status == "sent"


def test_promotion_needs_an_opt_in(db):
    make_user(db, "yes", prefs={"promotions": True})
    make_user(db, "no", prefs={"promotions": False})
    make_user(db, "never")
    b = make_broadcast(db, "promotion")
    run(db, ScriptedPush())
    assert statuses(db, b) == {"yes": "sent"}
    assert inbox_names(db) == ["yes"]


def test_at_most_two_promotions_in_seven_days(db):
    make_user(db, "keen", prefs={"promotions": True})
    push = ScriptedPush()
    for day in (0, 1):
        run_at = NOON + timedelta(days=day)
        make_broadcast(db, "promotion")
        run(db, push, now=run_at)
    third = make_broadcast(db, "promotion")
    run(db, push, now=NOON + timedelta(days=2))
    assert statuses(db, third) == {"keen": "skipped_limit"}
    assert len(push.sent) == 2
    # An announcement is not a promotion and is not counted or capped.
    news = make_broadcast(db)
    run(db, push, now=NOON + timedelta(days=2))
    assert statuses(db, news) == {"keen": "sent"}
    # Eight days after the first one, there is room again.
    later = make_broadcast(db, "promotion")
    run(db, push, now=NOON + timedelta(days=8))
    assert statuses(db, later) == {"keen": "sent"}


def test_promotion_waits_for_lagos_daytime(db):
    make_user(db, "yes", prefs={"promotions": True})
    b = make_broadcast(db, "promotion")
    push = ScriptedPush()
    run(db, push, now=NOON.replace(hour=19))  # 20:00 in Lagos
    db.refresh(b)
    assert b.status == "scheduled" and push.sent == []
    run(db, push, now=NOON + timedelta(days=1))
    db.refresh(b)
    assert b.status == "sent" and len(push.sent) == 1


def test_scheduled_for_later_and_unapproved_are_left_alone(db):
    make_user(db, "ada")
    later = make_broadcast(db, scheduled_at=NOON + timedelta(hours=1))
    waiting = make_broadcast(db, status="pending_approval")
    draft = make_broadcast(db, status="draft")
    push = ScriptedPush()
    run(db, push)
    assert push.sent == []
    assert [db.get(Broadcast, x.id).status for x in (later, waiting, draft)] == [
        "scheduled",
        "pending_approval",
        "draft",
    ]


def test_cancel_between_batches_stops_the_rest(db):
    for name in ("a", "b", "c"):
        make_user(db, name)
    b = make_broadcast(db)

    class CancelAfterFirst(ScriptedPush):
        async def send(self, **kwargs):
            await super().send(**kwargs)
            db.query(Broadcast).filter_by(id=b.id).update({"status": "cancelled"})
            db.commit()

    push = CancelAfterFirst()
    run(db, push, batch_size=1)
    assert len(push.sent) == 1
    assert sorted(statuses(db, b).values()) == ["pending", "pending", "sent"]
    db.refresh(b)
    assert b.status == "cancelled"


def test_eligibility_and_opt_in_are_checked_again_at_send_time(db):
    gone = make_user(db, "gone", prefs={"promotions": True})
    changed = make_user(db, "changed", prefs={"promotions": True})
    b = make_broadcast(db, "promotion", status="sending")
    for user in (gone, changed):
        db.add(BroadcastRecipient(broadcast_id=b.id, user_id=user.id))
    gone.access_state = UserAccessState.suspended
    db.query(NotificationPreference).filter_by(user_id=changed.id).update({"promotions": False})
    db.commit()
    push = ScriptedPush()
    run(db, push)
    assert statuses(db, b) == {"gone": "skipped", "changed": "skipped"}
    assert push.sent == [] and db.query(InboxNotification).count() == 0


def test_dead_tokens_are_removed_only_when_fcm_says_unregistered(db):
    make_user(db, "dead")
    make_user(db, "badpayload")
    make_user(db, "fine")
    b = make_broadcast(db)
    push = ScriptedPush(
        {
            "dead-0": DeadFCMToken("fcm 404 UNREGISTERED: gone"),
            "badpayload-0": DeadFCMToken("fcm 400 INVALID_ARGUMENT: nope"),
        }
    )
    run(db, push)
    assert statuses(db, b) == {"dead": "failed", "badpayload": "failed", "fine": "sent"}
    assert sorted(t.fcm_token for t in db.query(PushToken).all()) == ["badpayload-0", "fine-0"]


def test_an_fcm_outage_does_not_burn_the_audience(db):
    names = [f"u{i}" for i in range(6)]
    for name in names:
        make_user(db, name)
    b = make_broadcast(db)
    down = ScriptedPush({f"{n}-0": PushTemporaryFailure("fcm 503") for n in names})
    run(db, down)
    assert set(statuses(db, b).values()) == {"pending"}
    db.refresh(b)
    assert b.status == "sending"
    assert db.query(InboxNotification).count() == 6

    up = ScriptedPush()
    run(db, up, now=NOON + timedelta(minutes=1))
    assert set(statuses(db, b).values()) == {"sent"}
    assert len(up.sent) == 6
    assert db.query(InboxNotification).count() == 6  # not written twice


def test_a_crashed_batch_is_not_resent(db):
    user = make_user(db, "ada")
    b = make_broadcast(db, status="sending")
    db.add(
        BroadcastRecipient(
            broadcast_id=b.id,
            user_id=user.id,
            status="sending",
            claimed_at=NOON - timedelta(minutes=30),
        )
    )
    db.commit()
    push = ScriptedPush()
    run(db, push)
    assert push.sent == []
    assert statuses(db, b) == {"ada": "failed"}
    db.refresh(b)
    assert b.status == "sent"


def test_reach_counts(db):
    make_user(db, "a", tokens=2, prefs={"promotions": True})
    make_user(db, "b", tokens=0, prefs={"promotions": True, "announcements": False})
    make_user(db, "c", prefs={"announcements": False})
    make_user(db, "d", access_state=UserAccessState.closed)
    assert reach(db, "announcement", now=NOON) == {
        "recipients": 3,
        "push_recipients": 1,
        "devices": 2,
        "not_opted_in": 0,
        "weekly_limit_reached": 0,
    }
    assert reach(db, "promotion", now=NOON) == {
        "recipients": 2,
        "push_recipients": 1,
        "devices": 2,
        "not_opted_in": 1,
        "weekly_limit_reached": 0,
    }


def _six(db):
    names = [f"u{i}" for i in range(6)]
    for name in names:
        make_user(db, name)
    return names


def test_a_slow_fcm_is_never_sent_again(db):
    """A read timeout may have been delivered, so a retry could repeat it."""
    names = _six(db)
    b = make_broadcast(db)
    slow = PushTemporaryFailure("fcm network error")
    slow.__cause__ = httpx.ReadTimeout("slow")
    run(db, ScriptedPush({f"{n}-0": slow for n in names}))
    assert set(statuses(db, b).values()) == {"failed"}
    later = ScriptedPush()
    run(db, later, now=NOON + timedelta(minutes=1))
    assert later.sent == []
    db.refresh(b)
    assert b.status == "sent"


def test_retries_after_an_outage_are_limited(db):
    names = _six(db)
    b = make_broadcast(db)
    down = ScriptedPush({f"{n}-0": PushTemporaryFailure("fcm 503") for n in names})
    for minute in range(MAX_ATTEMPTS - 1):
        run(db, down, now=NOON + timedelta(minutes=minute))
    assert set(statuses(db, b).values()) == {"pending"}
    run(db, down, now=NOON + timedelta(minutes=MAX_ATTEMPTS))
    assert set(statuses(db, b).values()) == {"failed"}
    run(db, down, now=NOON + timedelta(minutes=MAX_ATTEMPTS + 1))
    db.refresh(b)
    assert b.status == "sent"


def test_a_wrong_fcm_project_keeps_every_token(db):
    names = _six(db)
    b = make_broadcast(db)
    wrong = DeadFCMToken("fcm 404 NOT_FOUND: Requested entity was not found.")
    run(db, ScriptedPush({f"{n}-0": wrong for n in names}))
    assert db.query(PushToken).count() == 6
    assert set(statuses(db, b).values()) == {"pending"}


def test_cancel_during_a_send_leaves_nothing_waiting(db):
    _six(db)
    b = make_broadcast(db)
    admin = db.query(AdminUser).one()

    class CancelWhileDown(ScriptedPush):
        async def send(self, **kwargs):
            if db.get(Broadcast, b.id).status != "cancelled":
                BroadcastService(db).cancel(actor=admin, broadcast_id=b.id, reason="stop it")
            raise PushTemporaryFailure("fcm 503")

    run(db, CancelWhileDown(), batch_size=5)
    assert set(statuses(db, b).values()) == {"skipped"}
