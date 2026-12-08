"""Task 6: push and email for user to user transfers (phase 5, L13, N8)."""

import re
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.db.models._enums import TransactionType
from app.db.models.notification_log import NotificationLog
from app.db.models.transaction import Transaction
from app.db.models.wallet import Wallet
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.email.fake import FakeEmailClient
from app.integrations.email.renderer import render_email
from app.integrations.push.fake import FakePushClient
from app.services.anchor_money_service import AnchorMoneyService, P2POutcome
from app.services.notification_service import (
    NotificationEvent,
    NotificationService,
    _email_subject,
    _push_copy,
    build_p2p_received_context,
    build_p2p_sent_context,
)
from app.services.wallet_service import InsufficientBalance
from tests.services.test_anchor_money_service_p2p import (
    DEP_A,
    DEP_B,
    MASTER,
    _bal,
    _mk_user,
    _request,
)

DASH = re.compile("[–—]")
UPGRADE_EMAIL = (
    "Your balance is above your account limit. Upgrade your account in the app to use it."
)


class _Logs:
    def __init__(self):
        self.text = ""


@pytest.fixture
def logs():
    from loguru import logger as log

    cap = _Logs()
    hid = log.add(lambda m: setattr(cap, "text", cap.text + str(m)), level="DEBUG")
    yield cap
    log.remove(hid)


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    from app.workers.tasks import anchor_tasks, notification_tasks

    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)
    queued: list[dict] = []

    def fake_dispatch(*, user_id, user_email, event, context):
        queued.append({"user_id": user_id, "email": user_email, "event": event, "context": context})

    monkeypatch.setattr(notification_tasks, "dispatch_delay", fake_dispatch)
    return queued


@pytest.fixture
def queued(_enabled):
    return _enabled


@pytest.fixture
def env(db_session, fake_redis):
    db = db_session
    a = _mk_user(db, "Ada", "Obi", DEP_A, "5500000001", "5000.00")
    b = _mk_user(db, "Bola", "Ade", DEP_B, "5500000002", "100.00")
    fake = FakeAnchorClient()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(DEP_A, 500_000)
    fake.set_balance(DEP_B, 10_000)
    fake.set_balance(MASTER, 10_000_000)
    clock = {"now": datetime.now(UTC)}
    svc = AnchorMoneyService(db, fake, fake_redis, now=lambda: clock["now"])
    return SimpleNamespace(db=db, fake=fake, svc=svc, a=a.id, b=b.id, ua=a, ub=b)


def _near_cap(env):
    """Recipient sits at the tier 2 cap, so the credit locks the wallet (N8)."""
    from app.services.wallet_service import _resolve_cap

    cap = _resolve_cap(env.ub.kyc_level)
    env.db.query(Wallet).filter_by(user_id=env.b).update({"balance": cap})
    env.db.commit()


async def _send(env, amount="100.00", narration=None, **kw):
    return await env.svc.send_p2p(
        sender_id=env.a,
        recipient_id=env.b,
        amount=Decimal(amount),
        narration=narration,
        idem_key="k1",
        **kw,
    )


def _by(queued, event, user_id):
    return [q for q in queued if q["event"] is event and q["user_id"] == str(user_id)]


# ── copy ────────────────────────────────────────────────────────────────────


def test_sender_push_copy_exact():
    ctx = build_p2p_sent_context(
        amount=Decimal("5000"),
        balance=Decimal("12000"),
        reference="R",
        recipient_name="Bola Ade",
    )
    copy = _push_copy(NotificationEvent.p2p_sent, ctx)
    assert copy.title == "Money sent"
    assert copy.body == "₦5,000.00 sent to Bola Ade. New balance ₦12,000.00."


def test_recipient_push_copy_exact():
    ctx = build_p2p_received_context(
        amount=Decimal("5000"), balance=Decimal("12000"), reference="R", sender_name="Ada Obi"
    )
    copy = _push_copy(NotificationEvent.p2p_received, ctx)
    assert copy.title == "Money received"
    assert copy.body == "₦5,000.00 from Ada Obi. New balance ₦12,000.00."


def test_recipient_push_includes_narration_when_set():
    ctx = build_p2p_received_context(
        amount=Decimal("5000"),
        balance=Decimal("12000"),
        reference="R",
        sender_name="Ada Obi",
        narration="rent",
    )
    copy = _push_copy(NotificationEvent.p2p_received, ctx)
    assert copy.body == "₦5,000.00 from Ada Obi. New balance ₦12,000.00. Note: rent"


def test_recipient_push_upgrade_copy_when_spend_locked():
    ctx = build_p2p_received_context(
        amount=Decimal("5000"),
        balance=Decimal("612000"),
        reference="R",
        sender_name="Ada Obi",
        narration="rent",
        over_cap=True,
    )
    copy = _push_copy(NotificationEvent.p2p_received, ctx)
    assert copy.title == "Money received"
    assert copy.body == "₦5,000.00 from Ada Obi. Upgrade your account to spend it. Note: rent"
    assert "balance" not in copy.body.lower()


def test_recipient_email_upgrade_paragraph_when_spend_locked():
    base = {
        "amount": Decimal("5000"),
        "balance": Decimal("612000"),
        "reference": "R",
        "sender_name": "Ada Obi",
    }
    for ctx, expect in (
        (build_p2p_received_context(**base, over_cap=True), True),
        (build_p2p_received_context(**base, over_cap=False), False),
    ):
        html, text = render_email("p2p_received", ctx)
        assert (UPGRADE_EMAIL in text) is expect
        assert (UPGRADE_EMAIL in html) is expect
        assert ("612,000.00" in text) is (not expect)
        assert "Ada Obi" in text and "R" in text


def test_email_templates_show_names_narration_reference():
    sent = build_p2p_sent_context(
        amount=Decimal("100"),
        balance=Decimal("4900"),
        reference="TMPT1",
        recipient_name="Bola Ade",
        narration="rent",
    )
    html, text = render_email("p2p_sent", sent)
    for body in (html, text):
        assert "Bola Ade" in body and "₦100.00" in body and "₦4,900.00" in body
        assert "rent" in body and "TMPT1" in body
    html, text = render_email("p2p_sent", {**sent, "narration": None})
    assert "Note" not in text and "Note" not in html


def test_copy_has_no_dashes():
    sent = build_p2p_sent_context(
        amount=Decimal("1"),
        balance=Decimal("2"),
        reference="R",
        recipient_name="A B",
        narration="n",
    )
    rec = build_p2p_received_context(
        amount=Decimal("1"), balance=Decimal("2"), reference="R", sender_name="A B", narration="n"
    )
    cap = {**rec, "over_cap": True}
    for ev, ctx in (
        (NotificationEvent.p2p_sent, sent),
        (NotificationEvent.p2p_received, rec),
        (NotificationEvent.p2p_received, cap),
    ):
        copy = _push_copy(ev, ctx)
        assert not DASH.search(copy.title + copy.body)
        assert not DASH.search(_email_subject(ev, ctx))
        for body in render_email(ev.value, ctx):
            assert not DASH.search(body)


# ── dispatch after commit ───────────────────────────────────────────────────


async def test_both_get_email_events_queued(env, queued):
    res = await _send(env, "100.00", narration="rent")
    assert res.outcome is P2POutcome.completed
    assert len(queued) == 2
    s = _by(queued, NotificationEvent.p2p_sent, env.a)[0]
    r = _by(queued, NotificationEvent.p2p_received, env.b)[0]
    assert s["email"] == env.ua.email and r["email"] == env.ub.email
    assert s["context"]["recipient_name"] == "Bola Ade"
    assert s["context"]["balance"] == "4,900.00"
    assert r["context"]["sender_name"] == "Ada Obi"
    assert r["context"]["balance"] == "200.00"
    assert r["context"]["narration"] == "rent"
    assert r["context"]["over_cap"] is False and r["context"]["suppress_push"] is False
    sent_tx = env.db.query(Transaction).filter_by(type=TransactionType.p2p_sent).one()
    got_tx = env.db.query(Transaction).filter_by(type=TransactionType.p2p_received).one()
    assert s["context"]["reference"] == sent_tx.reference
    assert r["context"]["reference"] == got_tx.reference


async def test_over_cap_recipient_gets_upgrade_context(env, queued):
    _near_cap(env)
    await _send(env, "100.00")
    r = _by(queued, NotificationEvent.p2p_received, env.b)[0]
    assert r["context"]["over_cap"] is True
    assert _push_copy(NotificationEvent.p2p_received, r["context"]).body == (
        "₦100.00 from Ada Obi. Upgrade your account to spend it."
    )
    s = _by(queued, NotificationEvent.p2p_sent, env.a)[0]
    assert "cap" not in str(s["context"]).lower() and "upgrade" not in str(s["context"]).lower()


async def test_request_paid_replaces_p2p_received_push(env, queued):
    rid = _request(env)  # requester b, payee a
    await _send(env, "100.00", narration="lunch", request_id=rid)
    r = _by(queued, NotificationEvent.p2p_received, env.b)[0]
    assert r["context"]["suppress_push"] is True
    assert _push_copy(NotificationEvent.p2p_received, r["context"]) is None  # email only
    paid = _by(queued, NotificationEvent.money_request_paid, env.b)[0]
    copy = _push_copy(NotificationEvent.money_request_paid, paid["context"])
    assert copy.title == "Request paid"
    assert copy.body == "Ada Obi paid your request of ₦100.00. New balance ₦200.00."
    # the email for p2p_received still renders and is addressed
    assert r["email"] == env.ub.email
    assert render_email("p2p_received", r["context"])[1]
    assert _by(queued, NotificationEvent.p2p_sent, env.a)


async def test_request_paid_upgrade_sentence_when_spend_locked(env, queued):
    _near_cap(env)
    rid = _request(env)
    await _send(env, "100.00", request_id=rid)
    paid = _by(queued, NotificationEvent.money_request_paid, env.b)[0]
    assert _push_copy(NotificationEvent.money_request_paid, paid["context"]).body == (
        "Ada Obi paid your request of ₦100.00. Upgrade your account to spend it."
    )


async def test_notify_after_commit_only(env, queued):
    with pytest.raises(InsufficientBalance):
        await _send(env, "5000.01")
    assert queued == []
    env.fake.freeze_destination(DEP_B)
    res = await _send(env, "100.00")
    assert res.outcome is not P2POutcome.completed
    assert queued == []


async def test_notify_twice_sends_once(env, queued):
    await _send(env, "100.00")
    sent_tx = env.db.query(Transaction).filter_by(type=TransactionType.p2p_sent).one()
    assert len(queued) == 2
    assert env.svc.notify_p2p_completed(sent_tx.id) is False
    assert len(queued) == 2


async def test_notify_failure_does_not_undo_money(env, monkeypatch):
    from app.workers.tasks import notification_tasks

    def boom(**k):
        raise RuntimeError("broker down")

    monkeypatch.setattr(notification_tasks, "dispatch_delay", boom)
    res = await _send(env, "100.00")
    assert res.outcome is P2POutcome.completed
    assert _bal(env, env.a) == Decimal("4900.00")
    assert _bal(env, env.b) == Decimal("200.00")


async def test_notification_logs_rows_for_both_users(env, queued, db_session):
    await _send(env, "100.00", narration="rent")
    email, push = FakeEmailClient(), FakePushClient()
    svc = NotificationService(email_client=email, push_client=push, db=db_session)
    for q in queued:
        await svc.dispatch(
            user_id=q["user_id"], user_email=q["email"], event=q["event"], context=q["context"]
        )
    rows = db_session.query(NotificationLog).all()
    seen = {(r.user_id, r.event, r.channel.value) for r in rows}
    assert (env.a, "p2p_sent", "email") in seen and (env.a, "p2p_sent", "push") in seen
    assert (env.b, "p2p_received", "email") in seen and (env.b, "p2p_received", "push") in seen


async def test_notification_never_logs_narration(env, queued, db_session, logs):
    secret = "SECRETNOTE-4411"
    await _send(env, "100.00", narration=secret)
    svc = NotificationService(
        email_client=FakeEmailClient(), push_client=FakePushClient(), db=db_session
    )
    for q in queued:
        await svc.dispatch(
            user_id=q["user_id"], user_email=q["email"], event=q["event"], context=q["context"]
        )
    assert secret not in logs.text
    for r in db_session.query(NotificationLog).all():
        assert secret not in (r.error or "")
    assert "Bola" not in logs.text and "Ada" not in logs.text


def test_over_cap_email_matches_push_copy_and_adds_paragraph():
    ctx = build_p2p_received_context(
        amount=Decimal("5000"),
        balance=Decimal("612000"),
        reference="R",
        sender_name="Ada Obi",
        over_cap=True,
    )
    html, text = render_email("p2p_received", ctx)
    for body in (html, text):
        assert "from Ada Obi. Upgrade your account to spend it." in body
        assert UPGRADE_EMAIL in body
        assert "New balance" not in body and "new balance" not in body


def test_html_emails_escape_name_and_narration():
    sent = build_p2p_sent_context(
        amount=Decimal("1"),
        balance=Decimal("2"),
        reference="R",
        recipient_name="<script>alert(1)</script>",
        narration="<b>hi</b>",
    )
    rec = build_p2p_received_context(
        amount=Decimal("1"),
        balance=Decimal("2"),
        reference="R",
        sender_name="<script>alert(1)</script>",
        narration="<b>hi</b>",
    )
    for tpl, ctx in (("p2p_sent", sent), ("p2p_received", rec)):
        html, _ = render_email(tpl, ctx)
        assert "<script>" not in html and "<b>hi</b>" not in html
        assert "&lt;script&gt;" in html and "&lt;b&gt;hi&lt;/b&gt;" in html
