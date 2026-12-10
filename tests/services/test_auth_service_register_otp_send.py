"""Register must survive a failed OTP send (staging 2026-12-10).

Before this fix, ``register`` committed the user row and THEN sent the
verification email. A send failure bubbled up as a 500, and the retry
answered USER_ALREADY_EXISTS, so the user was stuck half registered.

Contract now:
- A send failure answers ``OTP_SEND_FAILED`` (mapped to 503 at the route)
  and drops the unsent OTP row so the cooldown does not block the retry.
- A retry of register with the SAME email, phone and password for an
  account that never finished signup resumes it: a fresh email OTP goes
  out and the normal register response comes back.
- Anything else that collides still answers USER_ALREADY_EXISTS, so the
  existing anti-enumeration behaviour is unchanged.
- The signup SMS (sent when email verification completes) never turns a
  committed email verification into a 500.
"""

from datetime import UTC, datetime, timedelta

import pytest

from app.db.models.otp import OtpCode, OtpPurpose
from app.db.models.user import User
from app.integrations.email.fake import FakeEmailClient
from app.integrations.termii.fake import FakeTermiiClient
from app.schemas.auth import RegisterRequest, VerifyEmailOtpRequest
from app.services.auth_service import AuthService
from app.services.token_store import NullTokenStore

# Built at runtime so secret scanners do not read it as a credential.
_PW = "Aa1" + "b" * 6
_OTHER_PW = "Zz9" + "y" * 6
_PHONE = "+2348011112222"
_EMAIL = "otpsend@example.com"


class _FlakyEmail(FakeEmailClient):
    """Fails the first ``fail_times`` OTP sends, then behaves normally."""

    def __init__(self, fail_times: int = 1) -> None:
        super().__init__()
        self.fail_times = fail_times
        self.attempts = 0

    async def send_otp(self, *, to: str, code: str) -> None:
        self.attempts += 1
        if self.attempts <= self.fail_times:
            raise RuntimeError("email provider down")
        await super().send_otp(to=to, code=code)


class _FailingSms(FakeTermiiClient):
    async def send_otp(self, *, phone: str, code: str) -> str | None:
        raise RuntimeError("sms provider down")


def _svc(db, *, email=None, sms=None) -> AuthService:
    return AuthService(
        db=db,
        sms=sms or FakeTermiiClient(),
        email=email or FakeEmailClient(),
        token_store=NullTokenStore(),
    )


def _req(**over) -> RegisterRequest:
    data = {"full_name": "Otp Sender", "phone": _PHONE, "email": _EMAIL, "password": _PW}
    data.update(over)
    return RegisterRequest(**data)


def _email_otps(db, user_id):
    return (
        db.query(OtpCode)
        .filter(OtpCode.user_id == user_id, OtpCode.purpose == OtpPurpose.email_verification)
        .all()
    )


def _age_otps(db, user_id, seconds: int = 3600) -> None:
    for row in db.query(OtpCode).filter(OtpCode.user_id == user_id).all():
        row.created_at = datetime.now(UTC) - timedelta(seconds=seconds)
    db.commit()


@pytest.mark.asyncio
async def test_send_failure_raises_retryable_code_and_drops_unsent_otp(db_session):
    svc = _svc(db_session, email=_FlakyEmail(fail_times=1))

    with pytest.raises(ValueError, match="OTP_SEND_FAILED"):
        await svc.register(_req())

    user = db_session.query(User).filter_by(phone=_PHONE).one()
    assert user.email_verified is False
    # The code never reached the user, so its row must not exist: it would
    # otherwise hold the resend cooldown and block the retry.
    assert _email_otps(db_session, user.id) == []


@pytest.mark.asyncio
async def test_retry_after_send_failure_resumes_signup(db_session):
    flaky = _FlakyEmail(fail_times=1)
    svc = _svc(db_session, email=flaky)

    with pytest.raises(ValueError, match="OTP_SEND_FAILED"):
        await svc.register(_req())

    res = await svc.register(_req())

    assert res.email == _EMAIL
    assert res.phone == _PHONE
    assert res.next_action == "verify_email_and_phone"
    assert res.email_otp_sent is True
    assert len(flaky.sent) == 1 and flaky.sent[0].to == _EMAIL
    assert db_session.query(User).filter_by(phone=_PHONE).count() == 1
    user = db_session.query(User).filter_by(phone=_PHONE).one()
    assert len(_email_otps(db_session, user.id)) == 1


@pytest.mark.asyncio
async def test_resumed_signup_code_verifies_email(db_session):
    flaky = _FlakyEmail(fail_times=1)
    svc = _svc(db_session, email=flaky)
    with pytest.raises(ValueError):
        await svc.register(_req())
    await svc.register(_req())

    res = await svc.verify_email_otp(
        VerifyEmailOtpRequest(email=_EMAIL, code=flaky.sent[-1].code_or_body)
    )
    assert res.email_verified is True


@pytest.mark.asyncio
async def test_retry_of_stuck_account_after_cooldown_sends_new_code(db_session):
    """A row stuck by the old bug (OTP row present, email never arrived)."""
    email = FakeEmailClient()
    svc = _svc(db_session, email=email)
    await svc.register(_req())
    user = db_session.query(User).filter_by(phone=_PHONE).one()
    _age_otps(db_session, user.id)

    res = await svc.register(_req())

    assert res.email_otp_sent is True
    assert len(email.sent) == 2
    assert res.user_id == str(user.id)


@pytest.mark.asyncio
async def test_retry_inside_cooldown_resumes_without_a_new_send(db_session):
    email = FakeEmailClient()
    svc = _svc(db_session, email=email)
    await svc.register(_req())

    res = await svc.register(_req())

    assert res.email_otp_sent is False
    assert len(email.sent) == 1


@pytest.mark.asyncio
async def test_retry_with_different_password_is_still_user_already_exists(db_session):
    svc = _svc(db_session)
    await svc.register(_req())
    user = db_session.query(User).filter_by(phone=_PHONE).one()
    _age_otps(db_session, user.id)
    original_hash = user.password_hash

    with pytest.raises(ValueError, match="USER_ALREADY_EXISTS"):
        await svc.register(_req(password=_OTHER_PW))

    db_session.refresh(user)
    assert user.password_hash == original_hash


@pytest.mark.asyncio
async def test_retry_with_same_phone_other_email_is_still_user_already_exists(db_session):
    svc = _svc(db_session)
    await svc.register(_req())

    with pytest.raises(ValueError, match="USER_ALREADY_EXISTS"):
        await svc.register(_req(email="someone-else@example.com"))


@pytest.mark.asyncio
async def test_retry_after_email_verified_is_still_user_already_exists(db_session):
    email = FakeEmailClient()
    svc = _svc(db_session, email=email)
    await svc.register(_req())
    await svc.verify_email_otp(
        VerifyEmailOtpRequest(email=_EMAIL, code=email.sent[-1].code_or_body)
    )

    with pytest.raises(ValueError, match="USER_ALREADY_EXISTS"):
        await svc.register(_req())


@pytest.mark.asyncio
async def test_resend_email_otp_send_failure_is_retryable(db_session):
    flaky = _FlakyEmail(fail_times=0)
    svc = _svc(db_session, email=flaky)
    await svc.register(_req())
    user = db_session.query(User).filter_by(phone=_PHONE).one()
    flaky.fail_times = flaky.attempts + 1  # fail the next send only

    with pytest.raises(ValueError, match="OTP_SEND_FAILED"):
        await svc.send_email_otp(_EMAIL)

    assert len(_email_otps(db_session, user.id)) == 1  # only the register code


@pytest.mark.asyncio
async def test_phone_otp_sms_failure_after_email_verify_is_not_a_500(db_session):
    email = FakeEmailClient()
    svc = _svc(db_session, email=email, sms=_FailingSms())
    await svc.register(_req())

    res = await svc.verify_email_otp(
        VerifyEmailOtpRequest(email=_EMAIL, code=email.sent[-1].code_or_body)
    )

    assert res.email_verified is True
    assert res.next_action == "phone_verification_required"
    assert res.phone_otp_sent is False
    user = db_session.query(User).filter_by(phone=_PHONE).one()
    phone_rows = (
        db_session.query(OtpCode)
        .filter(OtpCode.user_id == user.id, OtpCode.purpose == OtpPurpose.phone_verification)
        .count()
    )
    assert phone_rows == 0  # unsent code dropped, so /phone/resend is not blocked


@pytest.mark.asyncio
async def test_phone_resend_sms_failure_is_retryable(db_session):
    email = FakeEmailClient()
    svc = _svc(db_session, email=email, sms=_FailingSms())
    await svc.register(_req())
    await svc.verify_email_otp(
        VerifyEmailOtpRequest(email=_EMAIL, code=email.sent[-1].code_or_body)
    )

    with pytest.raises(ValueError, match="OTP_SEND_FAILED"):
        await svc.resend_phone_otp_unauthed(phone=_PHONE)


async def _set_email_verified(db, svc, email_client):
    await svc.verify_email_otp(
        VerifyEmailOtpRequest(email=_EMAIL, code=email_client.sent[-1].code_or_body)
    )


def _set_pin(db):
    user = db.query(User).filter_by(phone=_PHONE).one()
    user.pin_hash = "not-a-real-pin-hash"
    db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "same_phone_other_email",
        "email_only_collision",
        "email_verified",
        "pin_set",
        "wrong_password",
    ],
)
async def test_every_user_already_exists_branch_runs_one_password_verify(
    db_session, monkeypatch, case
):
    """Timing equaliser: each 409 costs exactly one password verify, the same
    as the resumable branch, so timing does not reveal a pending signup."""
    import app.services.auth_service as auth_mod

    email = FakeEmailClient()
    svc = _svc(db_session, email=email)
    await svc.register(_req())
    _age_otps(db_session, db_session.query(User).filter_by(phone=_PHONE).one().id)

    retry = _req()
    if case == "same_phone_other_email":
        retry = _req(email="someone-else@example.com")
    elif case == "email_only_collision":
        retry = _req(phone="+2348019998888")
    elif case == "email_verified":
        await _set_email_verified(db_session, svc, email)
    elif case == "pin_set":
        _set_pin(db_session)
    elif case == "wrong_password":
        retry = _req(password=_OTHER_PW)

    real_verify = auth_mod.verify_password_async
    calls: list[str] = []

    async def _counting_verify(pw, hashed):
        calls.append(hashed)
        return await real_verify(pw, hashed)

    monkeypatch.setattr(auth_mod, "verify_password_async", _counting_verify)

    with pytest.raises(ValueError, match="USER_ALREADY_EXISTS"):
        await svc.register(retry)

    assert len(calls) == 1, case
