"""Gap 16: every user-facing notification also lands in the in-app inbox.

The inbox row copies the push title and body the dispatcher builds, plus the
same deep-link data the push carries (``event`` + ``reference``). It is written
whether or not the push is allowed by the user's preferences or reaches a
device: preferences decide interruptions, the inbox is the history.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.db.models.inbox_notification import InboxNotification
from app.db.models.notification_preference import NotificationPreference
from app.db.models.user import KycLevel, User
from app.integrations.email.fake import FakeEmailClient
from app.integrations.push.fake import FakePushClient
from app.services.inbox_service import CursorInvalid, InboxService
from app.services.notification_service import (
    NotificationEvent,
    NotificationService,
    build_bill_context,
)


def _user(db, n: int) -> User:
    u = User(
        email=f"inbox{n}@test.co",
        phone=f"+23480100{n:05d}",
        full_name="Inbox User",
        password_hash="x",
        kyc_level=KycLevel.tier_0,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _bill_ctx(reference="TMP-INBOX-1"):
    return build_bill_context(
        tx_type="airtime",
        amount=Decimal("500"),
        destination="08012345678",
        reference=reference,
        when="now",
        partial=False,
    )


def _dispatch(db, user, event, ctx, push=None):
    svc = NotificationService(
        email_client=FakeEmailClient(), push_client=push or FakePushClient(), db=db
    )
    asyncio.run(svc.dispatch(user_id=str(user.id), user_email=user.email, event=event, context=ctx))


def test_dispatch_writes_one_inbox_row_with_the_push_copy(db_session):
    user = _user(db_session, 1)
    push = FakePushClient()
    _dispatch(db_session, user, NotificationEvent.bill_success, _bill_ctx(), push)
    rows = db_session.query(InboxNotification).filter_by(user_id=user.id).all()
    assert len(rows) == 1
    row = rows[0]
    sent = push.sent[0]
    assert (row.title, row.body) == (sent.title, sent.body)
    assert row.event == "bill_success"
    assert row.reference == "TMP-INBOX-1"
    assert row.read_at is None


def test_event_without_push_copy_writes_nothing(db_session):
    user = _user(db_session, 2)
    _dispatch(db_session, user, NotificationEvent.refund_complete, {"reference": "X"})
    assert db_session.query(InboxNotification).count() == 0


def test_inbox_row_written_even_when_push_category_is_off(db_session):
    user = _user(db_session, 3)
    db_session.add(
        NotificationPreference(
            user_id=user.id,
            transaction_alerts=False,
            referral_updates=True,
            promotions=False,
            email_notifications=True,
        )
    )
    db_session.commit()
    push = FakePushClient()
    _dispatch(db_session, user, NotificationEvent.bill_success, _bill_ctx(), push)
    assert push.sent == []  # no interruption
    assert db_session.query(InboxNotification).filter_by(user_id=user.id).count() == 1


def test_inbox_failure_never_blocks_the_push(db_session, monkeypatch):
    user = _user(db_session, 4)

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(InboxService, "record", boom)
    push = FakePushClient()
    _dispatch(db_session, user, NotificationEvent.bill_success, _bill_ctx(), push)
    assert len(push.sent) == 1


def test_no_db_means_no_inbox_and_no_error():
    push = FakePushClient()
    svc = NotificationService(email_client=FakeEmailClient(), push_client=push)
    asyncio.run(
        svc.dispatch(
            user_id="00000000-0000-0000-0000-000000000001",
            user_email="",
            event=NotificationEvent.bill_success,
            context=_bill_ctx(),
        )
    )
    assert len(push.sent) == 1


def test_empty_reference_is_stored_as_null(db_session):
    user = _user(db_session, 5)
    _dispatch(db_session, user, NotificationEvent.bill_success, _bill_ctx(reference=""))
    assert db_session.query(InboxNotification).one().reference is None


# ─── InboxService paging and read state ────────────────────────────────────


def _seed(db, user, n, start=None):
    base = start or datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    rows = []
    for i in range(n):
        row = InboxNotification(
            user_id=user.id,
            event="bill_success",
            title=f"T{i}",
            body=f"B{i}",
            reference=f"R{i}",
        )
        row.created_at = base + timedelta(minutes=i)
        db.add(row)
        rows.append(row)
    db.commit()
    return rows


def test_page_newest_first_with_cursor_and_no_overlap(db_session):
    user = _user(db_session, 6)
    _seed(db_session, user, 5)
    svc = InboxService(db_session)
    first, cursor = svc.page(user.id, limit=2, cursor=None)
    assert [r.title for r in first] == ["T4", "T3"]
    assert cursor
    second, cursor2 = svc.page(user.id, limit=2, cursor=cursor)
    assert [r.title for r in second] == ["T2", "T1"]
    third, cursor3 = svc.page(user.id, limit=2, cursor=cursor2)
    assert [r.title for r in third] == ["T0"]
    assert cursor3 is None


def test_same_timestamp_rows_are_not_skipped(db_session):
    user = _user(db_session, 7)
    same = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    for i in range(3):
        row = InboxNotification(user_id=user.id, event="e", title=f"S{i}", body="b")
        row.created_at = same
        db_session.add(row)
    db_session.commit()
    svc = InboxService(db_session)
    seen, cursor = [], None
    while True:
        rows, cursor = svc.page(user.id, limit=1, cursor=cursor)
        seen += [r.title for r in rows]
        if cursor is None:
            break
    assert sorted(seen) == ["S0", "S1", "S2"]


@pytest.mark.parametrize("bad", ["garbage", "", "bm90LWEtY3Vyc29y", "a" * 300])
def test_bad_cursor_raises(db_session, bad):
    user = _user(db_session, 8)
    with pytest.raises(CursorInvalid):
        InboxService(db_session).page(user.id, limit=5, cursor=bad)


def test_unread_count_mark_read_and_read_all_are_per_user(db_session):
    me, other = _user(db_session, 9), _user(db_session, 10)
    mine = _seed(db_session, me, 3)
    _seed(db_session, other, 2)
    svc = InboxService(db_session)
    assert svc.unread_count(me.id) == 3
    row = svc.mark_read(me.id, mine[0].id)
    first_read_at = row.read_at
    assert first_read_at is not None
    assert svc.unread_count(me.id) == 2
    again = svc.mark_read(me.id, mine[0].id)  # idempotent, keeps the first time
    assert again.read_at == first_read_at
    assert svc.mark_read(other.id, mine[1].id) is None  # not theirs
    assert svc.mark_all_read(me.id) == 2
    assert svc.unread_count(me.id) == 0
    assert svc.unread_count(other.id) == 2


def test_no_inbox_row_for_an_anonymized_user(db_session):
    # Erasure runs once; a late webhook or a broadcast must not write PII back.
    user = _user(db_session, 11)
    user.anonymized_at = datetime.now(UTC)
    db_session.commit()
    push = FakePushClient()
    _dispatch(db_session, user, NotificationEvent.bill_success, _bill_ctx(), push)
    assert db_session.query(InboxNotification).filter_by(user_id=user.id).count() == 0


def test_user_inside_the_deletion_grace_still_gets_rows(db_session):
    # Still able to cancel the deletion; the purge removes these at anonymisation.
    user = _user(db_session, 12)
    user.deleted_at = datetime.now(UTC)
    user.is_active = False
    db_session.commit()
    _dispatch(db_session, user, NotificationEvent.bill_success, _bill_ctx())
    assert db_session.query(InboxNotification).filter_by(user_id=user.id).count() == 1
