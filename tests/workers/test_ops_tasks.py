"""send_ops_email: a plain-text alert to the configured ops mailbox."""

import pytest

from app.core.config import settings
from app.integrations.email.factory import get_fake_singleton
from app.workers.tasks.ops_tasks import send_ops_email


@pytest.fixture
def inbox(monkeypatch):
    box = get_fake_singleton()
    box.sent.clear()
    monkeypatch.setattr(settings, "OPS_ALERT_EMAIL", "ops@example.invalid", raising=False)
    yield box
    box.sent.clear()


def test_sends_to_the_ops_address(inbox):
    send_ops_email(subject="Subject A", body="Body A")
    assert [(m.to, m.subject, m.code_or_body) for m in inbox.sent] == [
        ("ops@example.invalid", "Subject A", "Body A")
    ]


def test_unset_address_skips_quietly(inbox, monkeypatch):
    monkeypatch.setattr(settings, "OPS_ALERT_EMAIL", None, raising=False)
    assert send_ops_email(subject="s", body="b") is None
    assert inbox.sent == []


def test_blank_address_counts_as_unset(inbox, monkeypatch):
    monkeypatch.setattr(settings, "OPS_ALERT_EMAIL", "   ", raising=False)
    send_ops_email(subject="s", body="b")
    assert inbox.sent == []


def test_provider_failure_is_swallowed_and_logged(inbox, monkeypatch):
    async def boom(**_):
        raise RuntimeError("resend down")

    monkeypatch.setattr(inbox, "send_text", boom)
    send_ops_email(subject="s", body="b")  # must not raise: ops mail is best effort


def test_several_comma_separated_addresses_each_get_the_mail(inbox, monkeypatch):
    monkeypatch.setattr(
        settings, "OPS_ALERT_EMAIL", " one@example.invalid , two@example.invalid,, ", raising=False
    )
    send_ops_email(subject="S", body="B")
    assert [m.to for m in inbox.sent] == ["one@example.invalid", "two@example.invalid"]


def test_one_failing_address_does_not_block_the_next(inbox, monkeypatch):
    monkeypatch.setattr(
        settings, "OPS_ALERT_EMAIL", "bad@example.invalid,good@example.invalid", raising=False
    )
    real = inbox.send_text

    async def flaky(*, to, **kw):
        if to.startswith("bad"):
            raise RuntimeError("rejected")
        await real(to=to, **kw)

    monkeypatch.setattr(inbox, "send_text", flaky)
    send_ops_email(subject="S", body="B")
    assert [m.to for m in inbox.sent] == ["good@example.invalid"]
