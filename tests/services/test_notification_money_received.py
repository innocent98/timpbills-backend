import re
from decimal import Decimal

from app.services.notification_service import (
    NotificationEvent,
    _email_subject,
    _push_copy,
    build_money_received_context,
)

DASH = re.compile("[–—]")


def test_money_received_push_copy_exact():
    ctx = build_money_received_context(
        amount=Decimal("5000"),
        balance=Decimal("12000"),
        reference="TMP123",
        sender_name="John Doe Smith",
    )
    copy = _push_copy(NotificationEvent.anchor_money_received, ctx)
    assert copy.title == "Money received"
    assert copy.body == "₦5,000.00 from John Doe Smith. New balance ₦12,000.00."


def test_money_received_push_copy_without_sender():
    ctx = build_money_received_context(
        amount=Decimal("5000"), balance=Decimal("12000"), reference="R", sender_name=None
    )
    copy = _push_copy(NotificationEvent.anchor_money_received, ctx)
    assert copy.body == "₦5,000.00 received. New balance ₦12,000.00."


def test_money_received_context_formats_money():
    ctx = build_money_received_context(
        amount=Decimal("1234567.5"), balance=Decimal("0"), reference="R", sender_name="  "
    )
    assert ctx["amount"] == "1,234,567.50"
    assert ctx["balance"] == "0.00"
    assert ctx["reference"] == "R"
    assert not ctx.get("sender_name")


def test_no_dashes_in_new_copy():
    ctx = build_money_received_context(
        amount=Decimal("5000"), balance=Decimal("1"), reference="R", sender_name="A B"
    )
    for ev, c in (
        (NotificationEvent.anchor_money_received, ctx),
        (
            NotificationEvent.anchor_account_opened,
            {"account_number": "55", "bank_name": "Providus Bank"},
        ),
    ):
        copy = _push_copy(ev, c)
        assert not DASH.search(copy.title + copy.body)
        assert not DASH.search(_email_subject(ev, c))


def test_account_opened_copy_mentions_receiving():
    copy = _push_copy(
        NotificationEvent.anchor_account_opened,
        {"account_number": "5500000001", "bank_name": "Providus Bank"},
    )
    assert copy.body == (
        "Your Timpbills account is ready. Account number 5500000001, Providus Bank. "
        "Share it to receive money from any bank."
    )
