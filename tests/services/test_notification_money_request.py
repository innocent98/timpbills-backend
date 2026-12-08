"""Task 6: money request pushes (L13, L19): push only, helpers for Task 7."""

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.db.models.money_request import MoneyRequest
from app.integrations.email.fake import FakeEmailClient
from app.integrations.push.fake import FakePushClient
from app.services.notification_service import (
    _EMAIL_TEMPLATES,
    EVENT_CATEGORY,
    NotificationCategory,
    NotificationEvent,
    NotificationService,
    _email_subject,
    _push_copy,
    build_money_request_declined_context,
    build_money_request_received_context,
    notify_money_request_declined,
    notify_money_request_received,
)
from tests.services.test_anchor_money_service_p2p import DEP_A, DEP_B, _mk_user

DASH = re.compile("[–—]")
REQUEST_EVENTS = (
    NotificationEvent.money_request_received,
    NotificationEvent.money_request_paid,
    NotificationEvent.money_request_declined,
)


@pytest.fixture
def queued(monkeypatch):
    from app.workers.tasks import notification_tasks

    out: list[dict] = []
    monkeypatch.setattr(
        notification_tasks,
        "dispatch_delay",
        lambda *, user_id, user_email, event, context: out.append(
            {"user_id": user_id, "event": event, "context": context}
        ),
    )
    return out


@pytest.fixture
def req(db_session):
    a = _mk_user(db_session, "Ada", "Obi", DEP_A, "5500000001", "5000.00")
    b = _mk_user(db_session, "Bola", "Ade", DEP_B, "5500000002", "100.00")
    r = MoneyRequest(
        requester_id=b.id,
        payee_id=a.id,
        amount=Decimal("2500"),
        narration="SECRET-REQ-NOTE",
        expires_at=datetime.now(UTC) + timedelta(days=7),
    )
    db_session.add(r)
    db_session.commit()
    return r, a, b


def test_request_received_push_exact_and_no_narration(db_session, req, queued):
    r, a, b = req
    assert notify_money_request_received(db_session, r.id) is True
    (q,) = queued
    assert q["user_id"] == str(a.id) and q["event"] is NotificationEvent.money_request_received
    copy = _push_copy(q["event"], q["context"])
    assert copy.title == "Money request"
    assert copy.body == "Bola Ade is requesting ₦2,500.00."
    assert "SECRET-REQ-NOTE" not in str(q["context"]) + copy.body


def test_request_declined_push_exact(db_session, req, queued):
    r, a, b = req
    assert notify_money_request_declined(db_session, r.id) is True
    (q,) = queued
    assert q["user_id"] == str(b.id) and q["event"] is NotificationEvent.money_request_declined
    copy = _push_copy(q["event"], q["context"])
    assert copy.title == "Request declined"
    assert copy.body == "Ada Obi declined your request of ₦2,500.00."
    assert "SECRET-REQ-NOTE" not in str(q["context"])


def test_request_events_have_no_email():
    for ev in REQUEST_EVENTS:
        assert _EMAIL_TEMPLATES[ev] is None
        assert EVENT_CATEGORY[ev] is NotificationCategory.transaction_alerts


async def test_request_dispatch_sends_push_and_no_email(db_session, req):
    r, a, b = req
    email, push = FakeEmailClient(), FakePushClient()
    svc = NotificationService(email_client=email, push_client=push, db=db_session)
    await svc.dispatch(
        user_id=str(a.id),
        user_email=a.email,
        event=NotificationEvent.money_request_received,
        context=build_money_request_received_context(
            amount=Decimal("2500"), requester_name="Bola Ade", request_id=str(r.id)
        ),
    )
    assert len(push.sent) == 1 and not email.sent


def test_helpers_never_raise_and_unknown_request_is_false(db_session, queued):
    assert notify_money_request_received(db_session, uuid4()) is False
    assert notify_money_request_declined(db_session, uuid4()) is False
    assert queued == []


def test_helper_swallows_queue_failure(db_session, req, monkeypatch):
    from app.workers.tasks import notification_tasks

    def boom(**k):
        raise RuntimeError("broker down")

    monkeypatch.setattr(notification_tasks, "dispatch_delay", boom)
    r, _a, _b = req
    notify_money_request_received(db_session, r.id)  # must not raise


def test_request_copy_has_no_dashes():
    rec = build_money_request_received_context(
        amount=Decimal("1"), requester_name="A B", request_id="x"
    )
    dec = build_money_request_declined_context(
        amount=Decimal("1"), payee_name="A B", request_id="x"
    )
    for ev, ctx in (
        (NotificationEvent.money_request_received, rec),
        (NotificationEvent.money_request_declined, dec),
    ):
        copy = _push_copy(ev, ctx)
        assert not DASH.search(copy.title + copy.body)
        assert not DASH.search(_email_subject(ev, ctx))
