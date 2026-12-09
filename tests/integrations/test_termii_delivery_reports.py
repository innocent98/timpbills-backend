"""Termii message id capture + delivery-report webhook (PR 3b).

Docs: https://developers.termii.com (messaging-api, events-and-reports).
A successful /api/sms/send returns ``message_id``. The delivery report is a
JSON POST to the URL set in the Termii console, signed with
``X-Termii-Signature`` (HMAC SHA512 of the payload).
"""
import base64
import hashlib
import hmac
import json
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_db
from app.core.config import settings
from app.core.limiter import limiter
from app.db.models.notification_log import (
    NotificationChannel,
    NotificationLog,
    NotificationLogStatus,
)
from app.integrations.termii.client import TermiiClient
from app.integrations.termii.fake import FakeTermiiClient
from app.integrations.termii.signature import verify_termii_signature
from app.main import app
from app.services.notification_log_service import NotificationLogService
from tests.integrations.test_termii_channel import _patch_async_client

_SECRET = "test-termii-webhook-secret"
URL = "/api/v1/webhooks/termii"


def _sign(raw: bytes, secret: str = _SECRET) -> str:
    return hmac.new(secret.encode(), raw, hashlib.sha512).hexdigest()


# ── client returns the message id ────────────────────────────────────────

@pytest.mark.asyncio
async def test_send_otp_returns_message_id(monkeypatch):
    monkeypatch.setattr("app.integrations.termii.client.settings.TERMII_API_KEY", "k")
    patcher, _ = _patch_async_client()
    with patcher:
        mid = await TermiiClient().send_otp(phone="+2348011111111", code="123456")
    assert mid == "9122821270554876574"


@pytest.mark.asyncio
async def test_send_text_returns_message_id(monkeypatch):
    monkeypatch.setattr("app.integrations.termii.client.settings.TERMII_API_KEY", "k")
    patcher, _ = _patch_async_client()
    with patcher:
        mid = await TermiiClient().send_text(phone="+2348011111111", message="hi")
    assert mid == "9122821270554876574"


@pytest.mark.asyncio
async def test_fake_client_returns_distinct_message_ids():
    fake = FakeTermiiClient()
    a = await fake.send_otp(phone="+2348011111111", code="1")
    b = await fake.send_text(phone="+2348011111111", message="x")
    assert a and b and a != b


# ── signature ────────────────────────────────────────────────────────────

def test_signature_accepts_hex_hmac_sha512():
    raw = b'{"message_id":"1"}'
    assert verify_termii_signature(raw, _sign(raw), _SECRET)


def test_signature_accepts_base64_hmac_sha512():
    raw = b'{"message_id":"1"}'
    digest = hmac.new(_SECRET.encode(), raw, hashlib.sha512).digest()
    assert verify_termii_signature(raw, base64.b64encode(digest).decode(), _SECRET)


@pytest.mark.parametrize("header", [None, "", "deadbeef"])
def test_signature_rejects_missing_or_wrong(header):
    assert not verify_termii_signature(b"{}", header, _SECRET)


def test_signature_rejects_tampered_body():
    sig = _sign(b'{"status":"Delivered"}')
    assert not verify_termii_signature(b'{"status":"Failed"}', sig, _SECRET)


# ── webhook ──────────────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def client(db_session, monkeypatch):
    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    monkeypatch.setattr(settings, "TERMII_WEBHOOK_SECRET", _SECRET)
    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    limiter.enabled = True
    app.dependency_overrides.clear()


def _sms_row(db, message_id="MSG-1") -> NotificationLog:
    svc = NotificationLogService(db=db)
    row = svc.record_pending(
        user_id=None, event="otp", channel=NotificationChannel.sms, provider="termii",
    )
    svc.mark_sent(row, provider_reference=message_id)
    return row


async def _post(client, payload, *, sign=True, secret=_SECRET):
    raw = json.dumps(payload).encode()
    headers = {"content-type": "application/json"}
    if sign:
        headers["X-Termii-Signature"] = _sign(raw, secret)
    return await client.post(URL, content=raw, headers=headers)


@pytest.mark.asyncio
async def test_delivered_report_marks_row_delivered(client, db_session):
    row = _sms_row(db_session)
    r = await _post(client, {"type": "outbound", "message_id": "MSG-1",
                             "receiver": "2348011111111", "status": "Delivered"})
    assert r.status_code == 200
    db_session.refresh(row)
    assert row.delivery_status == "delivered"
    assert row.delivered_at is not None
    assert row.status == NotificationLogStatus.sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "termii_status",
    ["Message Failed", "Rejected", "Expired", "DND Active on Phone Number", "Failed"],
)
async def test_terminal_failure_report_marks_row_failed(client, db_session, termii_status):
    row = _sms_row(db_session)
    r = await _post(client, {"message_id": "MSG-1", "status": termii_status})
    assert r.status_code == 200
    db_session.refresh(row)
    assert row.delivery_status == "failed"
    assert row.status == NotificationLogStatus.failed
    assert termii_status in (row.error or "")


@pytest.mark.asyncio
async def test_status_is_case_insensitive(client, db_session):
    row = _sms_row(db_session)
    await _post(client, {"message_id": "MSG-1", "status": "DELIVERED"})
    db_session.refresh(row)
    assert row.delivery_status == "delivered"


@pytest.mark.asyncio
async def test_non_terminal_status_recorded_without_changing_row_status(client, db_session):
    row = _sms_row(db_session)
    await _post(client, {"message_id": "MSG-1", "status": "Message Sent"})
    db_session.refresh(row)
    assert row.delivery_status == "sent"
    assert row.delivered_at is None
    assert row.status == NotificationLogStatus.sent


@pytest.mark.asyncio
async def test_late_non_terminal_report_does_not_downgrade_delivered(client, db_session):
    row = _sms_row(db_session)
    await _post(client, {"message_id": "MSG-1", "status": "Delivered"})
    await _post(client, {"message_id": "MSG-1", "status": "Message Sent"})
    db_session.refresh(row)
    assert row.delivery_status == "delivered"


@pytest.mark.asyncio
async def test_delivered_overrides_earlier_failure(client, db_session):
    """Carriers can report a late delivery after a failure; the handset got it."""
    row = _sms_row(db_session)
    await _post(client, {"message_id": "MSG-1", "status": "Message Failed"})
    await _post(client, {"message_id": "MSG-1", "status": "Delivered"})
    db_session.refresh(row)
    assert row.delivery_status == "delivered"
    assert row.status == NotificationLogStatus.sent


@pytest.mark.asyncio
async def test_replayed_report_is_idempotent(client, db_session):
    row = _sms_row(db_session)
    await _post(client, {"message_id": "MSG-1", "status": "Delivered"})
    db_session.refresh(row)
    first = row.delivered_at
    r = await _post(client, {"message_id": "MSG-1", "status": "Delivered"})
    assert r.status_code == 200
    db_session.refresh(row)
    assert row.delivered_at == first


@pytest.mark.asyncio
async def test_unknown_message_id_is_acknowledged(client, db_session):
    r = await _post(client, {"message_id": "NOPE", "status": "Delivered"})
    assert r.status_code == 200
    assert r.json()["data"]["matched"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"status": "Delivered"}, {"message_id": "MSG-1"}, [1, 2]])
async def test_payload_without_id_or_status_is_acknowledged(client, db_session, payload):
    row = _sms_row(db_session)
    r = await _post(client, payload)
    assert r.status_code == 200
    db_session.refresh(row)
    assert row.delivery_status is None


@pytest.mark.asyncio
async def test_bad_signature_is_rejected_and_row_untouched(client, db_session):
    row = _sms_row(db_session)
    r = await _post(client, {"message_id": "MSG-1", "status": "Delivered"}, secret="wrong")
    assert r.status_code == 401
    db_session.refresh(row)
    assert row.delivery_status is None


@pytest.mark.asyncio
async def test_missing_signature_is_rejected(client, db_session):
    _sms_row(db_session)
    r = await _post(client, {"message_id": "MSG-1", "status": "Delivered"}, sign=False)
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_unconfigured_secret_fails_closed(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "TERMII_WEBHOOK_SECRET", None)
    row = _sms_row(db_session)
    r = await _post(client, {"message_id": "MSG-1", "status": "Delivered"})
    assert r.status_code == 500
    db_session.refresh(row)
    assert row.delivery_status is None


@pytest.mark.asyncio
async def test_only_matches_termii_sms_rows(client, db_session):
    """A same-valued provider_reference on another provider must not be touched."""
    svc = NotificationLogService(db=db_session)
    other = svc.record_pending(
        user_id=None, event="otp", channel=NotificationChannel.email, provider="resend",
    )
    svc.mark_sent(other, provider_reference="MSG-1")
    r = await _post(client, {"message_id": "MSG-1", "status": "Delivered"})
    assert r.status_code == 200
    db_session.refresh(other)
    assert other.delivery_status is None


# ── OTP funnel stores the id ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_otp_send_stores_message_id_on_log_row(db_session):
    from app.integrations.email.fake import FakeEmailClient
    from app.services.auth_service import AuthService
    from app.services.token_store import NullTokenStore

    sms = FakeTermiiClient()
    svc = AuthService(db=db_session, sms=sms, email=FakeEmailClient(), token_store=NullTokenStore())
    await svc._send_otp_sms(phone="+2348011119999", code="123456", user_id=None)
    row = (
        db_session.query(NotificationLog)
        .filter(NotificationLog.channel == NotificationChannel.sms).one()
    )
    assert row.status == NotificationLogStatus.sent
    assert row.provider_reference
    assert row.sent_at is not None
