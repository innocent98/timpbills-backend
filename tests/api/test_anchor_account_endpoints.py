"""App endpoints for the Anchor account: GET /account/bank and the BVN phone
re-verify pair POST /account/bank/phone/{start,confirm}.

Uses the fake Anchor client and fake SMS; the OTP is read from the fake SMS
outbox, never from a response body."""

import base64
from datetime import UTC, date, datetime, timedelta

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient
from loguru import logger

import tests.e2e.test_auth_full_flows as _e2e_mod
from app.api.deps import (
    get_db,
    get_email_provider,
    get_redis,
    get_token_store,
    reset_fake_email,
    reset_fake_sms,
)
from app.api.v1.endpoints.anchor_account import get_anchor_client
from app.core.config import settings
from app.core.limiter import limiter
from app.core.pii_crypto import encrypt_pii
from app.db.models.anchor_account import AnchorAccount
from app.db.models.anchor_account import AnchorAccountStatus as S
from app.db.models.otp import OtpCode, OtpPurpose
from app.db.models.user import KycLevel, User
from app.integrations.anchor.errors import AnchorUnavailable
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.anchor.schemas import CustomerInput
from app.integrations.email.fake import FakeEmailClient
from app.integrations.termii import factory as termii_factory
from app.main import app
from app.services.token_store import RedisTokenStore
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

BVN = "22222222211"
BVN_PHONE_LOCAL = "08031234567"
BVN_PHONE_E164 = "+2348031234567"
URL = "/api/v1/account/bank"
_email_client = FakeEmailClient()


@pytest.fixture(autouse=True)
def _pii_keys(monkeypatch):
    monkeypatch.setattr(
        settings, "PII_ENCRYPTION_KEYS", "k1:" + base64.b64encode(b"\x01" * 32).decode()
    )
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k1")
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", "b" * 40)
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)


@pytest.fixture
def fake_anchor():
    return FakeAnchorClient()


@pytest_asyncio.fixture
async def client(db_session, fake_anchor):
    def _get_db():
        yield db_session

    fake_redis = FakeRedis(decode_responses=True)

    async def _get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = lambda: RedisTokenStore(redis=fake_redis)
    app.dependency_overrides[get_email_provider] = lambda: _email_client
    app.dependency_overrides[get_redis] = _get_redis
    app.dependency_overrides[get_anchor_client] = lambda: fake_anchor
    reset_fake_sms()
    reset_fake_email()
    _email_client.sent.clear()
    orig = _e2e_mod._e2e_email_client
    _e2e_mod._e2e_email_client = _email_client
    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    limiter.enabled = True
    _e2e_mod._e2e_email_client = orig
    await fake_redis.aclose()
    app.dependency_overrides.clear()


@pytest.fixture
def enqueued(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        "app.workers.tasks.anchor_tasks.open_anchor_account.delay", lambda uid: calls.append(uid)
    )
    return calls


@pytest.fixture
def log_lines():
    records: list[str] = []
    sink = logger.add(lambda m: records.append(m.record["message"]), level="DEBUG")
    yield records
    logger.remove(sink)


def _sms():
    return termii_factory.get_fake_singleton().sent


async def _setup(client, db, *, status=S.phone_reverify, bvn_phone=BVN_PHONE_LOCAL, **row_kw):
    _, headers = await _seed_logged_in_user(client)
    user = db.query(User).filter(User.email == "e@e.co").one()
    user.bvn_ciphertext = encrypt_pii(BVN)
    user.date_of_birth = date(1995, 3, 4)
    user.gender = "female"
    row = AnchorAccount(user_id=user.id, status=status, attempts=0, gender="Female", **row_kw)
    if bvn_phone:
        row.bvn_phone_ciphertext = encrypt_pii(bvn_phone)
        row.bvn_phone_masked = f"{'•' * 7}{bvn_phone[-4:]}"
    db.add(row)
    db.commit()
    return user, row, headers


async def _customer(fake, row, db, *, phone="08000010001"):
    cust = await fake.create_customer(
        CustomerInput(
            first_name="Ada",
            last_name="Obi",
            email="e@e.co",
            phone_local=phone,
            address_line1="12 Marina Road",
            city="Ikeja",
            state="Lagos",
            user_ref="u",
        )
    )
    row.customer_id = cust.id
    row.kyc_phone = phone
    db.commit()
    return cust


def _otps(db):
    return db.query(OtpCode).filter(OtpCode.purpose == OtpPurpose.bvn_phone)


def _row(db, user) -> AnchorAccount:
    db.expire_all()
    return db.query(AnchorAccount).filter_by(user_id=user.id).one()


async def _start(client, headers, body=None):
    return await client.post(f"{URL}/phone/start", json=body or {}, headers=headers)


async def _confirm(client, headers, code):
    return await client.post(f"{URL}/phone/confirm", json={"code": code}, headers=headers)


# ── GET /account/bank ────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_status_flag_off(client, db_session, monkeypatch):
    _, _, headers = await _setup(client, db_session)
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)
    r = await client.get(URL, headers=headers)
    assert r.status_code == 200
    assert r.json()["data"] == {"enabled": False}


@pytest.mark.asyncio
async def test_status_requires_auth(client):
    assert (await client.get(URL)).status_code == 401


@pytest.mark.asyncio
async def test_status_active_shape(client, db_session):
    _, _, headers = await _setup(
        client,
        db_session,
        status=S.active,
        account_number="5100000001",
        account_name="ADA OBI",
        bank_name="PROVIDUS BANK",
    )
    data = (await client.get(URL, headers=headers)).json()["data"]
    assert data == {
        "enabled": True,
        "status": "active",
        "account_number": "5100000001",
        "account_name": "ADA OBI",
        "bank_name": "PROVIDUS BANK",
        "bvn_phone_masked": None,
        "needs_phone_input": False,
        "message": None,
        "bvn_step_available": False,
        "activation_available": False,
        "receiving_enabled": True,
    }


@pytest.mark.asyncio
async def test_status_phone_reverify_masked_never_full(client, db_session):
    _, _, headers = await _setup(client, db_session)
    r = await client.get(URL, headers=headers)
    data = r.json()["data"]
    assert data["status"] == "phone_reverify"
    assert data["bvn_phone_masked"].endswith("4567")
    assert data["needs_phone_input"] is False
    assert BVN_PHONE_LOCAL not in r.text and "8031234567" not in r.text and BVN not in r.text


@pytest.mark.asyncio
async def test_status_needs_phone_input_when_bvn_phone_unknown(client, db_session):
    _, _, headers = await _setup(client, db_session, bvn_phone=None)
    data = (await client.get(URL, headers=headers)).json()["data"]
    assert data["needs_phone_input"] is True
    assert data["bvn_phone_masked"] is None


@pytest.mark.asyncio
async def test_status_no_row_is_awaiting_bvn(client):
    _, headers = await _seed_logged_in_user(client)
    data = (await client.get(URL, headers=headers)).json()["data"]
    assert data["enabled"] is True and data["status"] == "awaiting_bvn"
    assert data["needs_phone_input"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "level,expected",
    [(KycLevel.tier_1, True), (KycLevel.tier_2, False), (KycLevel.tier_3, False)],
)
async def test_bvn_step_available_follows_the_kyc_start_rule(client, db_session, level, expected):
    _, headers = await _seed_logged_in_user(client)
    user = db_session.query(User).filter(User.email == "e@e.co").one()
    user.kyc_level = level
    db_session.commit()
    data = (await client.get(URL, headers=headers)).json()["data"]
    assert data["status"] == "awaiting_bvn" and data["bvn_step_available"] is expected


@pytest.mark.asyncio
async def test_bvn_step_unavailable_for_tier2_user_with_anchor_row(client, db_session):
    user, _, headers = await _setup(client, db_session, status=S.awaiting_bvn)
    user.kyc_level = KycLevel.tier_2
    db_session.commit()
    data = (await client.get(URL, headers=headers)).json()["data"]
    assert data["bvn_step_available"] is False


@pytest.mark.asyncio
async def test_bvn_step_true_for_tier1_user_with_awaiting_row(client, db_session):
    user, _, headers = await _setup(client, db_session, status=S.awaiting_bvn)
    user.kyc_level = KycLevel.tier_1
    db_session.commit()
    data = (await client.get(URL, headers=headers)).json()["data"]
    assert data["bvn_step_available"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,reason,message",
    [
        (
            S.kyc_rejected,
            "bvn_in_use",
            "We could not confirm your BVN details. Our team will review and contact you.",
        ),
        (
            S.kyc_rejected,
            "phone_update_refused",
            "We could not update the phone on your account. Our team will review and contact you.",
        ),
        (
            S.kyc_error,
            None,
            "Still working on it. We will notify you when your account is ready.",
        ),
        (S.kyc_pending, None, None),
    ],
)
async def test_status_messages(client, db_session, status, reason, message):
    _, _, headers = await _setup(client, db_session, status=status, rejection_reason=reason)
    data = (await client.get(URL, headers=headers)).json()["data"]
    assert data["message"] == message
    if message:
        assert "—" not in message and "–" not in message
    assert "rejection_reason" not in data


@pytest.mark.asyncio
async def test_status_before_the_account_exists_names_the_partner_bank(client, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "ANCHOR_PARTNER_BANK_NAME", "Partner Test Bank")
    _, headers = await _seed_logged_in_user(client)
    data = (await client.get(URL, headers=headers)).json()["data"]
    assert data["status"] == "awaiting_bvn" and data["account_number"] is None
    assert data["bank_name"] == "Partner Test Bank"


@pytest.mark.asyncio
async def test_status_row_without_a_bank_name_yet_falls_back_to_the_partner(client, db_session, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "ANCHOR_PARTNER_BANK_NAME", "Partner Test Bank")
    _, _, headers = await _setup(client, db_session, status=S.kyc_pending)
    data = (await client.get(URL, headers=headers)).json()["data"]
    assert data["account_number"] is None and data["bank_name"] == "Partner Test Bank"


@pytest.mark.asyncio
async def test_status_active_keeps_the_banks_own_name_over_the_setting(client, db_session, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "ANCHOR_PARTNER_BANK_NAME", "Partner Test Bank")
    _, _, headers = await _setup(
        client, db_session, status=S.active, account_number="5100000001",
        account_name="ADA OBI", bank_name="PROVIDUS BANK",
    )
    data = (await client.get(URL, headers=headers)).json()["data"]
    assert data["bank_name"] == "PROVIDUS BANK"


@pytest.mark.asyncio
async def test_bank_name_is_null_before_the_account_when_the_setting_is_unset(client, db_session, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "ANCHOR_PARTNER_BANK_NAME", None)
    _, headers = await _seed_logged_in_user(client)
    assert (await client.get(URL, headers=headers)).json()["data"]["bank_name"] is None


def test_partner_bank_name_has_no_code_default():
    # Sandbox issues Providus, live Anchor issues 9PSB: a code default would be
    # wrong in one of them, so the value must come from the environment.
    from app.core.config import Settings

    assert Settings.model_fields["ANCHOR_PARTNER_BANK_NAME"].default is None


@pytest.mark.asyncio
async def test_flag_off_body_is_unchanged(client, db_session, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)
    _, headers = await _seed_logged_in_user(client)
    assert (await client.get(URL, headers=headers)).json()["data"] == {"enabled": False}


# ── POST phone/start ─────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_start_uses_bvn_phone_and_ignores_body(client, db_session):
    user, _, headers = await _setup(client, db_session)
    r = await _start(client, headers, {"phone": "08099999999"})
    assert r.status_code == 200
    from app.core.config import settings

    assert r.json()["data"] == {"sent": True, "resend_available_in": settings.OTP_RESEND_COOLDOWN_SECONDS}
    assert len(_sms()) == 1 and _sms()[0].phone == BVN_PHONE_E164
    code = _sms()[0].code_or_message
    assert code not in r.text and BVN_PHONE_LOCAL not in r.text
    otp = _otps(db_session).one()
    assert otp.purpose == OtpPurpose.bvn_phone and otp.user_id == user.id
    assert otp.code_hash != code


@pytest.mark.asyncio
async def test_start_requires_phone_when_unknown(client, db_session):
    _, _, headers = await _setup(client, db_session, bvn_phone=None)
    r = await _start(client, headers)
    assert r.status_code == 422 and r.json()["error"]["code"] == "PHONE_REQUIRED"
    assert _sms() == []
    r = await _start(client, headers, {"phone": "12345"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PHONE_FORMAT"
    r = await _start(client, headers, {"phone": "0803 123 4567"})
    assert r.status_code == 200
    assert _sms()[0].phone == BVN_PHONE_E164


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [S.active, S.kyc_pending, S.kyc_rejected, S.awaiting_bvn])
async def test_start_409_outside_phone_reverify(client, db_session, status):
    _, _, headers = await _setup(client, db_session, status=status)
    r = await _start(client, headers)
    assert r.status_code == 409 and r.json()["error"]["code"] == "NOT_IN_PHONE_REVERIFY"
    assert _sms() == []


@pytest.mark.asyncio
async def test_start_409_without_row(client):
    _, headers = await _seed_logged_in_user(client)
    r = await _start(client, headers)
    assert r.status_code == 409 and r.json()["error"]["code"] == "NOT_IN_PHONE_REVERIFY"


@pytest.mark.asyncio
async def test_start_cooldown_and_daily_cap(client, db_session, monkeypatch):
    user, _, headers = await _setup(client, db_session)
    assert (await _start(client, headers)).status_code == 200
    r = await _start(client, headers)
    assert r.status_code == 429 and r.json()["error"]["code"] == "OTP_COOLDOWN_ACTIVE"
    assert len(_sms()) == 1
    # Daily cap: no cooldown for this purpose, but the day's total is spent.
    _otps(db_session).delete()
    for _ in range(settings.OTP_RESEND_DAILY_CAP):
        db_session.add(
            OtpCode(
                user_id=user.id,
                code_hash="x",
                purpose=OtpPurpose.password_reset,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
    db_session.commit()
    r = await _start(client, headers)
    assert r.status_code == 429 and r.json()["error"]["code"] == "OTP_DAILY_CAP_EXCEEDED"


@pytest.mark.asyncio
async def test_start_send_failure_drops_otp(client, db_session, monkeypatch):
    _, _, headers = await _setup(client, db_session)

    async def boom(self, *, phone, code):
        raise RuntimeError("termii down")

    monkeypatch.setattr("app.integrations.termii.fake.FakeTermiiClient.send_otp", boom)
    r = await _start(client, headers)
    assert r.status_code == 503 and r.json()["error"]["code"] == "OTP_SEND_FAILED"
    assert _otps(db_session).count() == 0


@pytest.mark.asyncio
async def test_start_requires_auth(client):
    assert (await client.post(f"{URL}/phone/start", json={})).status_code == 401
    assert (await client.post(f"{URL}/phone/confirm", json={"code": "123456"})).status_code == 401


# ── POST phone/confirm ───────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_confirm_happy_path(client, db_session, fake_anchor, enqueued, log_lines):
    user, row, headers = await _setup(client, db_session)
    cust = await _customer(fake_anchor, row, db_session)
    login_phone = user.phone
    await _start(client, headers)
    code = _sms()[0].code_or_message

    r = await _confirm(client, headers, code)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "kyc_pending" and data["enabled"] is True
    assert fake_anchor._customer_inputs[cust.id].phone_local == BVN_PHONE_LOCAL
    assert cust.id in fake_anchor._submitted and fake_anchor.bvn_registry[BVN] == cust.id
    row = _row(db_session, user)
    assert row.kyc_phone == BVN_PHONE_LOCAL and row.status == S.kyc_pending
    assert row.lease_until is None
    assert db_session.get(User, user.id).phone == login_phone
    assert enqueued == [str(user.id)]
    assert _otps(db_session).one().used_at is not None
    for blob in (r.text, *log_lines):
        assert code not in blob and BVN not in blob and BVN_PHONE_LOCAL not in blob
    # Replay of a used code fails: the row has moved on.
    r = await _confirm(client, headers, code)
    assert r.status_code == 409 and r.json()["error"]["code"] == "NOT_IN_PHONE_REVERIFY"


@pytest.mark.asyncio
async def test_confirm_with_user_supplied_phone_sends_that_phone(
    client, db_session, fake_anchor, enqueued
):
    user, row, headers = await _setup(client, db_session, bvn_phone=None)
    cust = await _customer(fake_anchor, row, db_session)
    await _start(client, headers, {"phone": "+2348055500011"})
    r = await _confirm(client, headers, _sms()[0].code_or_message)
    assert r.status_code == 200
    assert fake_anchor._customer_inputs[cust.id].phone_local == "08055500011"
    assert _row(db_session, user).kyc_phone == "08055500011"


@pytest.mark.asyncio
async def test_confirm_wrong_code_three_times_then_locked(
    client, db_session, fake_anchor, enqueued
):
    user, row, headers = await _setup(client, db_session)
    await _customer(fake_anchor, row, db_session)
    await _start(client, headers)
    good = _sms()[0].code_or_message
    bad = "000000" if good != "000000" else "111111"
    for _ in range(3):
        r = await _confirm(client, headers, bad)
        assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_OTP"
    r = await _confirm(client, headers, good)
    assert r.status_code == 429 and r.json()["error"]["code"] == "OTP_ATTEMPTS_EXCEEDED"
    assert _row(db_session, user).status == S.phone_reverify
    assert enqueued == []


@pytest.mark.asyncio
async def test_confirm_rejects_other_purpose_otp(client, db_session, fake_anchor, enqueued):
    from app.core.security import hash_pin

    user, row, headers = await _setup(client, db_session)
    await _customer(fake_anchor, row, db_session)
    db_session.add(
        OtpCode(
            user_id=user.id,
            phone=user.phone,
            code_hash=hash_pin("123456"),
            purpose=OtpPurpose.phone_verification,
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
    )
    db_session.commit()
    r = await _confirm(client, headers, "123456")
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_OTP"
    assert _row(db_session, user).status == S.phone_reverify and enqueued == []


@pytest.mark.asyncio
async def test_confirm_expired(client, db_session, fake_anchor, enqueued):
    user, row, headers = await _setup(client, db_session)
    await _customer(fake_anchor, row, db_session)
    await _start(client, headers)
    code = _sms()[0].code_or_message
    otp = _otps(db_session).one()
    otp.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db_session.commit()
    r = await _confirm(client, headers, code)
    assert r.status_code == 410 and r.json()["error"]["code"] == "OTP_EXPIRED"
    assert enqueued == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [S.active, S.kyc_pending, S.kyc_rejected])
async def test_confirm_409_outside_phone_reverify(client, db_session, status):
    _, _, headers = await _setup(client, db_session, status=status)
    r = await _confirm(client, headers, "123456")
    assert r.status_code == 409 and r.json()["error"]["code"] == "NOT_IN_PHONE_REVERIFY"


@pytest.mark.asyncio
async def test_confirm_without_otp_is_invalid(client, db_session):
    _, _, headers = await _setup(client, db_session)
    r = await _confirm(client, headers, "123456")
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_OTP"


@pytest.mark.asyncio
async def test_confirm_rejects_malformed_code(client, db_session):
    _, _, headers = await _setup(client, db_session)
    for bad in ("12345", "1234567", "abcdef", ""):
        r = await _confirm(client, headers, bad)
        assert r.status_code == 422


@pytest.mark.asyncio
async def test_confirm_already_submitted_marks_rejected(client, db_session, fake_anchor, enqueued):
    user, row, headers = await _setup(client, db_session)
    cust = await _customer(fake_anchor, row, db_session)
    fake_anchor._submitted.add(cust.id)
    await _start(client, headers)
    r = await _confirm(client, headers, _sms()[0].code_or_message)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["status"] == "kyc_rejected"
    assert data["message"] == (
        "We could not update the phone on your account. Our team will review and contact you."
    )
    row = _row(db_session, user)
    assert row.rejection_reason == "phone_update_refused" and row.lease_until is None
    assert _otps(db_session).one().used_at is not None
    assert enqueued == []


@pytest.mark.asyncio
async def test_confirm_without_customer_sets_phone_and_customer_pending(
    client, db_session, enqueued
):
    user, _, headers = await _setup(client, db_session, kyc_phone=None)
    await _start(client, headers)
    r = await _confirm(client, headers, _sms()[0].code_or_message)
    assert r.status_code == 200 and r.json()["data"]["status"] == "customer_pending"
    row = _row(db_session, user)
    assert row.kyc_phone == BVN_PHONE_LOCAL and row.customer_id is None
    assert enqueued == [str(user.id)]


@pytest.mark.asyncio
async def test_confirm_respects_live_lease(client, db_session, fake_anchor, enqueued):
    user, row, headers = await _setup(client, db_session)
    await _customer(fake_anchor, row, db_session)
    await _start(client, headers)
    row.lease_until = datetime.now(UTC) + timedelta(seconds=60)
    db_session.commit()
    r = await _confirm(client, headers, _sms()[0].code_or_message)
    assert r.status_code == 409 and r.json()["error"]["code"] == "ACCOUNT_BUSY"
    assert _otps(db_session).one().used_at is None  # not burned
    assert _row(db_session, user).status == S.phone_reverify and enqueued == []


@pytest.mark.asyncio
async def test_confirm_anchor_unavailable_keeps_state_and_code(
    client, db_session, fake_anchor, enqueued
):
    user, row, headers = await _setup(client, db_session)
    await _customer(fake_anchor, row, db_session)
    await _start(client, headers)
    code = _sms()[0].code_or_message
    fake_anchor.fail_next(503)
    r = await _confirm(client, headers, code)
    assert r.status_code == 503 and r.json()["error"]["code"] == "ANCHOR_UNAVAILABLE"
    row = _row(db_session, user)
    assert row.status == S.phone_reverify and row.lease_until is None
    assert _otps(db_session).one().used_at is None
    # Same code works on retry.
    r = await _confirm(client, headers, code)
    assert r.status_code == 200 and r.json()["data"]["status"] == "kyc_pending"


@pytest.mark.asyncio
async def test_confirm_verify_failure_falls_back_to_customer_pending(
    client, db_session, fake_anchor, enqueued, monkeypatch
):
    user, row, headers = await _setup(client, db_session)
    cust = await _customer(fake_anchor, row, db_session)

    async def boom(*a, **k):
        raise AnchorUnavailable(503, "down")

    monkeypatch.setattr(fake_anchor, "verify_customer_tier2", boom)
    await _start(client, headers)
    r = await _confirm(client, headers, _sms()[0].code_or_message)
    assert r.status_code == 200 and r.json()["data"]["status"] == "customer_pending"
    row = _row(db_session, user)
    assert row.kyc_phone == BVN_PHONE_LOCAL and row.lease_until is None
    assert fake_anchor._customer_inputs[cust.id].phone_local == BVN_PHONE_LOCAL
    assert enqueued == [str(user.id)]


def test_post_endpoints_are_rate_limited_per_user():
    keys = [k for k in limiter._route_limits if "anchor_account" in k]
    assert len(keys) == 3  # phone/start, phone/confirm, activate
    for k in keys:
        (lim,) = limiter._route_limits[k]
        assert "5 per 1 minute" in str(lim.limit)
        assert lim.key_func.__name__ == "per_user_or_ip"


@pytest.mark.asyncio
async def test_post_endpoints_gated_when_flag_off(client, db_session, monkeypatch):
    _, _, headers = await _setup(client, db_session)
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)
    for r in (await _start(client, headers), await _confirm(client, headers, "123456")):
        assert r.status_code == 409 and r.json()["error"]["code"] == "ANCHOR_DISABLED"
    assert _sms() == []


@pytest.mark.asyncio
async def test_confirm_requires_otp_phone_to_match_bvn_phone(
    client, db_session, fake_anchor, enqueued
):
    user, row, headers = await _setup(client, db_session)
    await _customer(fake_anchor, row, db_session)
    await _start(client, headers)
    code = _sms()[0].code_or_message
    otp = _otps(db_session).one()
    otp.phone = "+2348099999999"  # code was sent elsewhere
    db_session.commit()
    r = await _confirm(client, headers, code)
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_OTP"
    assert _row(db_session, user).status == S.phone_reverify and enqueued == []


@pytest.mark.asyncio
async def test_confirm_rejects_otp_minted_for_another_user(
    client, db_session, fake_anchor, enqueued
):
    from app.core.security import hash_pin

    user, row, headers = await _setup(client, db_session)
    await _customer(fake_anchor, row, db_session)
    other = User(email="o@o.co", phone="+2348000010099", full_name="O", password_hash="x")
    db_session.add(other)
    db_session.commit()
    db_session.add(
        OtpCode(
            user_id=other.id,
            phone=BVN_PHONE_E164,
            code_hash=hash_pin("123456"),
            purpose=OtpPurpose.bvn_phone,
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
    )
    db_session.commit()
    r = await _confirm(client, headers, "123456")
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_OTP"
    assert _row(db_session, user).status == S.phone_reverify and enqueued == []


@pytest.mark.asyncio
async def test_used_code_cannot_be_replayed_even_back_in_phone_reverify(
    client, db_session, fake_anchor, enqueued
):
    user, row, headers = await _setup(client, db_session)
    await _customer(fake_anchor, row, db_session)
    await _start(client, headers)
    code = _sms()[0].code_or_message
    assert (await _confirm(client, headers, code)).status_code == 200
    row = _row(db_session, user)
    row.status = S.phone_reverify
    db_session.commit()
    r = await _confirm(client, headers, code)
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_OTP"
    assert len(enqueued) == 1


@pytest.mark.asyncio
async def test_retry_after_outage_succeeds_once(client, db_session, fake_anchor, enqueued):
    user, row, headers = await _setup(client, db_session)
    await _customer(fake_anchor, row, db_session)
    await _start(client, headers)
    code = _sms()[0].code_or_message
    fake_anchor.fail_next(503)
    assert (await _confirm(client, headers, code)).status_code == 503
    assert (await _confirm(client, headers, code)).status_code == 200
    assert (await _confirm(client, headers, code)).status_code == 409  # moved on
    assert enqueued == [str(user.id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", list(S))
async def test_receiving_enabled_true_only_for_active(client, db_session, status):
    _, _, headers = await _setup(client, db_session, status=status)
    data = (await client.get(URL, headers=headers)).json()["data"]
    assert data["receiving_enabled"] is (status == S.active)


@pytest.mark.asyncio
async def test_receiving_enabled_false_without_row(client):
    _, headers = await _seed_logged_in_user(client)
    data = (await client.get(URL, headers=headers)).json()["data"]
    assert data["receiving_enabled"] is False


@pytest.mark.asyncio
async def test_confirm_refused_releases_l5_bvn(client, db_session, fake_anchor, enqueued):
    """A refused phone update on an L5 row is terminal and cannot be fixed by
    retyping the BVN: the stored BVN is released (so it never squats the blind
    index), no re-entry is counted, and the user is sent to support."""
    from app.core.pii_crypto import blind_index

    user, row, headers = await _setup(client, db_session, bvn_source="l5")
    user.bvn_bidx = blind_index(BVN)
    db_session.commit()
    cust = await _customer(fake_anchor, row, db_session)
    fake_anchor._submitted.add(cust.id)
    await _start(client, headers)
    r = await _confirm(client, headers, _sms()[0].code_or_message)
    assert r.json()["data"]["status"] == "kyc_rejected"
    db_session.expire_all()
    user = db_session.get(User, user.id)
    assert user.bvn_ciphertext is None and user.bvn_bidx is None
    row = db_session.get(AnchorAccount, row.id)
    assert row.l5_reentries == 0
