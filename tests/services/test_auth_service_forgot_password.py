import pytest

from app.services.auth_service import AuthService
from app.schemas.auth import RegisterRequest, VerifyEmailOtpRequest
from app.integrations.termii.fake import FakeTermiiClient
from app.integrations.email.fake import FakeEmailClient
from app.db.models.otp import OtpCode, OtpPurpose
from app.db.models.user import User
from app.services.token_store import NullTokenStore


async def _register(svc, sms, em, phone="+2348011111111"):
    email = f"forgot_{phone[-4:]}@test.co"
    req = RegisterRequest(full_name="Forgot User", phone=phone, email=email, password="Secret1!")
    await svc.register(req)
    code = em.sent[-1].code_or_body
    await svc.verify_email_otp(VerifyEmailOtpRequest(email=email, code=code))
    # A fully signed-up user: reset SMS goes only to a verified phone.
    svc._db.query(User).filter_by(phone=phone).update({"is_phone_verified": True})
    svc._db.commit()


@pytest.mark.asyncio
async def test_forgot_password_sends_otp(db_session):
    sms = FakeTermiiClient()
    em = FakeEmailClient()
    svc = AuthService(db=db_session, sms=sms, email=em, token_store=NullTokenStore())
    await _register(svc, sms, em)
    sms.sent.clear()  # clear previous messages

    await svc.forgot_password("+2348011111111")

    assert len(sms.sent) == 1
    otp = (
        db_session.query(OtpCode)
        .filter_by(phone="+2348011111111", purpose=OtpPurpose.password_reset)
        .one()
    )
    assert otp is not None


@pytest.mark.asyncio
async def test_forgot_password_silent_for_unknown(db_session):
    sms = FakeTermiiClient()
    em = FakeEmailClient()
    svc = AuthService(db=db_session, sms=sms, email=em, token_store=NullTokenStore())

    # Should not raise, should not send SMS
    await svc.forgot_password("ghost@test.co")
    assert len(sms.sent) == 0


# ---------------------------------------------------------------------------
# 2026-10-13: email delivery + SMS resilience
# (docs/superpowers/specs/2026-10-13-password-reset-email-delivery-design.md)
# ---------------------------------------------------------------------------

from app.db.models.notification_log import (  # noqa: E402
    NotificationChannel,
    NotificationLog,
    NotificationLogStatus,
)
from app.integrations.base import SmsSendError  # noqa: E402

RESET_SUBJECT = "Your Timpbills password reset code"


class _RejectingSms(FakeTermiiClient):
    """Mimics a carrier/route rejection surfaced by the Termii client."""

    async def send_otp(self, *, phone: str, code: str) -> None:
        raise SmsSendError("termii send failed: rejected")


class _FailingEmail(FakeEmailClient):
    async def send_text(self, *, to, subject, html, text=None) -> None:
        raise RuntimeError("resend down")


def _svc(db_session, sms=None, em=None):
    sms = sms if sms is not None else FakeTermiiClient()
    em = em if em is not None else FakeEmailClient()
    return AuthService(db=db_session, sms=sms, email=em, token_store=NullTokenStore()), sms, em


async def _verified_user(svc, sms, em, phone):
    await _register(svc, sms, em, phone=phone)
    sms.sent.clear()
    em.sent.clear()
    return f"forgot_{phone[-4:]}@test.co"


def _reset_emails(em):
    return [m for m in em.sent if m.subject == RESET_SUBJECT]


def _otp_log_rows(db, channel):
    return (
        db.query(NotificationLog)
        .filter(NotificationLog.event == "otp", NotificationLog.channel == channel)
        .order_by(NotificationLog.created_at)
        .all()
    )


@pytest.mark.asyncio
async def test_phone_identifier_sends_sms_and_email_with_same_code(db_session):
    svc, sms, em = _svc(db_session)
    email = await _verified_user(svc, sms, em, "+2348011112001")

    await svc.forgot_password("08011112001")

    assert len(sms.sent) == 1
    mails = _reset_emails(em)
    assert len(mails) == 1
    assert mails[0].to == email
    code = sms.sent[0].code_or_message
    assert code in mails[0].code_or_body
    assert db_session.query(OtpCode).filter_by(purpose=OtpPurpose.password_reset).count() == 1


@pytest.mark.asyncio
async def test_email_identifier_sends_email_only(db_session):
    svc, sms, em = _svc(db_session)
    email = await _verified_user(svc, sms, em, "+2348011112002")

    await svc.forgot_password(email.upper())

    assert sms.sent == []
    assert len(_reset_emails(em)) == 1


@pytest.mark.asyncio
async def test_unverified_email_identifier_falls_back_to_sms(db_session):
    svc, sms, em = _svc(db_session)
    phone = "+2348011112003"
    await svc.register(RegisterRequest(
        full_name="Unverified", phone=phone, email="unverified_2003@test.co", password="Secret1!",
    ))
    db_session.query(User).filter_by(phone=phone).update({"is_phone_verified": True})
    db_session.commit()
    sms.sent.clear()
    em.sent.clear()

    await svc.forgot_password("unverified_2003@test.co")

    assert _reset_emails(em) == []
    assert len(sms.sent) == 1
    assert sms.sent[0].phone == phone


@pytest.mark.asyncio
async def test_phone_identifier_skips_unverified_email(db_session):
    svc, sms, em = _svc(db_session)
    phone = "+2348011112004"
    await svc.register(RegisterRequest(
        full_name="Unverified", phone=phone, email="unverified_2004@test.co", password="Secret1!",
    ))
    db_session.query(User).filter_by(phone=phone).update({"is_phone_verified": True})
    db_session.commit()
    sms.sent.clear()
    em.sent.clear()

    await svc.forgot_password(phone)

    assert len(sms.sent) == 1
    assert _reset_emails(em) == []


@pytest.mark.asyncio
async def test_sms_rejection_still_delivers_email_and_logs_both(db_session):
    seed_svc, seed_sms, em = _svc(db_session)
    await _verified_user(seed_svc, seed_sms, em, "+2348011112005")
    db_session.query(NotificationLog).delete()
    db_session.commit()
    svc, _, _ = _svc(db_session, sms=_RejectingSms(), em=em)

    await svc.forgot_password("+2348011112005")  # must not raise

    assert len(_reset_emails(em)) == 1
    [sms_row] = _otp_log_rows(db_session, NotificationChannel.sms)
    assert sms_row.status is NotificationLogStatus.failed
    [email_row] = _otp_log_rows(db_session, NotificationChannel.email)
    assert email_row.status is NotificationLogStatus.sent
    assert email_row.provider == "resend"


@pytest.mark.asyncio
async def test_every_channel_failing_raises(db_session):
    seed_svc, seed_sms, seed_em = _svc(db_session)
    await _verified_user(seed_svc, seed_sms, seed_em, "+2348011112006")
    svc, _, _ = _svc(db_session, sms=_RejectingSms(), em=_FailingEmail())

    with pytest.raises(Exception):
        await svc.forgot_password("+2348011112006")


@pytest.mark.asyncio
async def test_repeat_request_inside_cooldown_sends_nothing(db_session):
    svc, sms, em = _svc(db_session)
    await _verified_user(svc, sms, em, "+2348011112007")

    await svc.forgot_password("+2348011112007")
    sms.sent.clear()
    em.sent.clear()
    await svc.forgot_password("+2348011112007")  # silent, no raise

    assert sms.sent == []
    assert _reset_emails(em) == []
    assert db_session.query(OtpCode).filter_by(purpose=OtpPurpose.password_reset).count() == 1


@pytest.mark.asyncio
async def test_total_failure_does_not_start_cooldown(db_session):
    """Nothing went out, so a retry inside the cooldown must mint and send."""
    seed_svc, seed_sms, seed_em = _svc(db_session)
    await _verified_user(seed_svc, seed_sms, seed_em, "+2348011112008")
    down, _, _ = _svc(db_session, sms=_RejectingSms(), em=_FailingEmail())
    with pytest.raises(Exception):
        await down.forgot_password("+2348011112008")
    assert db_session.query(OtpCode).filter_by(purpose=OtpPurpose.password_reset).count() == 0

    up, sms, em = _svc(db_session)
    await up.forgot_password("+2348011112008")

    assert len(sms.sent) == 1
    assert len(_reset_emails(em)) == 1


@pytest.mark.asyncio
async def test_email_identifier_falls_back_to_sms_when_email_send_fails(db_session):
    seed_svc, seed_sms, seed_em = _svc(db_session)
    email = await _verified_user(seed_svc, seed_sms, seed_em, "+2348011112009")
    sms = FakeTermiiClient()
    svc, _, _ = _svc(db_session, sms=sms, em=_FailingEmail())

    await svc.forgot_password(email)  # must not raise

    assert len(sms.sent) == 1


# ---------------------------------------------------------------------------
# 2026-12-09 hardening: no SMS to an unverified phone, nothing for accounts in
# the deletion grace window.
# ---------------------------------------------------------------------------

from datetime import UTC, datetime  # noqa: E402



def _no_code_sent(db, sms, em):
    assert sms.sent == []
    assert _reset_emails(em) == []
    assert db.query(OtpCode).filter_by(purpose=OtpPurpose.password_reset).count() == 0


@pytest.mark.asyncio
async def test_soft_deleted_account_gets_no_code(db_session):
    svc, sms, em = _svc(db_session)
    email = await _verified_user(svc, sms, em, "+2348011113001")
    user = db_session.query(User).filter_by(email=email).one()
    user.is_active = False
    user.deleted_at = datetime.now(UTC)
    db_session.commit()

    await svc.forgot_password("08011113001")
    await svc.forgot_password(email)

    _no_code_sent(db_session, sms, em)


@pytest.mark.asyncio
async def test_unverified_phone_never_receives_an_sms(db_session):
    """Anyone can register with a phone number they do not own; a reset code to
    that number would hand the account to its real owner's neighbour."""
    svc, sms, em = _svc(db_session)
    email = await _verified_user(svc, sms, em, "+2348011113002")
    db_session.query(User).filter_by(email=email).update({"is_phone_verified": False})
    db_session.commit()

    await svc.forgot_password("08011113002")

    assert sms.sent == []
    assert len(_reset_emails(em)) == 1  # the verified email is still a route


@pytest.mark.asyncio
async def test_unverified_phone_and_unverified_email_gets_nothing(db_session):
    svc, sms, em = _svc(db_session)
    phone = "+2348011113003"
    await svc.register(RegisterRequest(
        full_name="Unverified", phone=phone, email="unverified_3003@test.co", password="Secret1!",
    ))
    sms.sent.clear()
    em.sent.clear()
    db_session.query(User).filter_by(phone=phone).update({"is_phone_verified": False})
    db_session.commit()

    await svc.forgot_password(phone)
    await svc.forgot_password("unverified_3003@test.co")

    _no_code_sent(db_session, sms, em)


@pytest.mark.asyncio
async def test_reset_password_refuses_a_soft_deleted_account(db_session):
    svc, sms, em = _svc(db_session)
    email = await _verified_user(svc, sms, em, "+2348011113004")
    await svc.forgot_password(email)
    code = _reset_emails(em)[0].code_or_body
    user = db_session.query(User).filter_by(email=email).one()
    user.is_active = False
    user.deleted_at = datetime.now(UTC)
    db_session.commit()

    with pytest.raises(ValueError, match="USER_NOT_FOUND"):
        await svc.reset_password(email, code.strip()[-6:], "NewSecret1!")
