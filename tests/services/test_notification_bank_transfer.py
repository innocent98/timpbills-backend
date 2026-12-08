"""Push and email for bank transfers out (phase 6, Task 4, L23)."""
# ruff: noqa: F811 (shared fixtures are imported from the bank service tests)

import re
from decimal import Decimal

import pytest

from app.integrations.email.renderer import render_email
from app.services import notification_service
from app.services.notification_service import (
    NotificationEvent,
    _email_subject,
    _push_copy,
    build_bank_transfer_context,
)
from tests.services.test_anchor_money_service_bank import (  # noqa: F401
    ACCT_NO,
    _enabled,
    _nip,
    _send,
    env,
)

DASH = re.compile("[–—]")


@pytest.fixture
def sent(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(
        notification_service,
        "_dispatch_safely",
        lambda uid, email, event, ctx: calls.append((uid, event, ctx)),
    )
    return calls


def _ctx(refund=None):
    return build_bank_transfer_context(
        amount=Decimal("10000"),
        reference="TMPB1",
        account_name="ZZTESTNAME ZZSURNAME",
        bank_name="ACCESS BANK",
        refund=refund,
    )


def test_push_copy_exact_each_state_no_dashes():
    ok = _push_copy(NotificationEvent.bank_transfer_successful, _ctx())
    assert (ok.title, ok.body) == (
        "Transfer successful",
        "₦10,000.00 sent to ZZTESTNAME ZZSURNAME, ACCESS BANK.",
    )
    bad = _push_copy(NotificationEvent.bank_transfer_failed, _ctx(Decimal("10060")))
    assert (bad.title, bad.body) == (
        "Transfer failed",
        "Your transfer of ₦10,000.00 to ZZTESTNAME ZZSURNAME did not go through. "
        "₦10,060.00 is back in your balance.",
    )
    rev = _push_copy(NotificationEvent.bank_transfer_reversed, _ctx(Decimal("10060")))
    assert (rev.title, rev.body) == (
        "Transfer returned",
        "Your transfer of ₦10,000.00 to ZZTESTNAME ZZSURNAME was returned by the bank. "
        "₦10,060.00 is back in your balance.",
    )
    for ev in (
        NotificationEvent.bank_transfer_successful,
        NotificationEvent.bank_transfer_failed,
        NotificationEvent.bank_transfer_reversed,
    ):
        ctx = _ctx(Decimal("1"))
        copy = _push_copy(ev, ctx)
        html, text = render_email(ev.value, ctx)
        for blob in (copy.title, copy.body, _email_subject(ev, ctx), html, text):
            assert not DASH.search(blob)
        assert "TMPB1" in text and "TMPB1" in html


async def test_notify_after_commit_and_once(env, sent):  # noqa: F811
    res = await _send(env, "100.00")
    tx_id = _nip(env).transaction_id
    assert sent == []  # a PENDING accept pushes nothing
    svc = env.svc
    assert svc.notify_bank_transfer(tx_id, "successful") is True
    assert svc.notify_bank_transfer(tx_id, "successful") is False
    assert [e for _, e, _ in sent] == [NotificationEvent.bank_transfer_successful]
    env.db.expire_all()
    from app.db.models.transaction import Transaction

    assert env.db.get(Transaction, tx_id).meta["notified_successful"] is True
    assert res.tx_reference == sent[0][2]["reference"]


async def test_notifications_never_contain_account_number(env, sent):  # noqa: F811
    await _send(env, "100.00", narration="rent for the flat")
    row = _nip(env)
    for state in ("successful", "failed", "reversed"):
        env.svc.notify_bank_transfer(row.transaction_id, state)
    assert len(sent) == 3
    for _, event, ctx in sent:
        copy = _push_copy(event, ctx)
        html, text = render_email(event.value, ctx)
        for blob in (str(ctx), copy.title, copy.body, _email_subject(event, ctx), html, text):
            assert ACCT_NO not in blob and "rent for the flat" not in blob


async def test_sync_failure_sends_no_push(env, sent):  # noqa: F811
    env.fake.set_nip_outcome("FAILED", "INVALID_ACCOUNT")
    await _send(env, "100.00")
    assert sent == []


def test_failed_copy_variant_when_nothing_was_debited():
    ctx = _ctx(None)
    copy = _push_copy(NotificationEvent.bank_transfer_failed, ctx)
    assert copy.body == (
        "Your transfer of ₦10,000.00 to ZZTESTNAME ZZSURNAME did not go through. "
        "No money left your account."
    )
    html, text = render_email("bank_transfer_failed", ctx)
    for blob in (copy.body, html, text):
        assert not DASH.search(blob)
    assert "No money left your account." in text and "is back in your balance" not in text
