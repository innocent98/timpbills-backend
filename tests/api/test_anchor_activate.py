"""POST /account/bank/activate (L5) at the HTTP boundary."""

# ruff: noqa: F811
import base64
import logging
from datetime import date

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

import tests.e2e.test_auth_full_flows as _e2e_mod
from app.api.deps import (
    get_db,
    get_email_provider,
    get_redis,
    get_token_store,
    reset_fake_email,
    reset_fake_sms,
)
from app.core.config import settings
from app.core.limiter import limiter
from app.core.pii_crypto import blind_index, encrypt_pii
from app.db.models.kyc_record import KycRecord
from app.db.models.user import KycLevel, User
from app.main import app
from app.integrations.email.fake import FakeEmailClient
from app.services import anchor_rollout
from app.services.token_store import RedisTokenStore
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

BVN = "22222222211"
WRONG = "22222222299"
URL = "/api/v1/account/bank"
_email_client = FakeEmailClient()
ADDR = {"line1": "12 Marina Road", "city": "Ikeja", "state": "Lagos"}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(
        settings, "PII_ENCRYPTION_KEYS", "k1:" + base64.b64encode(b"\x01" * 32).decode()
    )
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k1")
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", "b" * 40)
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)


@pytest.fixture
def enqueued(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        "app.workers.tasks.anchor_tasks.open_anchor_account.delay", lambda uid: calls.append(uid)
    )
    return calls


@pytest_asyncio.fixture
async def client(db_session):
    def _get_db():
        yield db_session

    fake_redis = FakeRedis(decode_responses=True)

    async def _get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_redis] = _get_redis
    app.dependency_overrides[get_token_store] = lambda: RedisTokenStore(redis=fake_redis)
    app.dependency_overrides[get_email_provider] = lambda: _email_client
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


async def _setup(client, db, *, kyc=KycLevel.tier_2, masked="•••••••••11", passed=True):
    _, headers = await _seed_logged_in_user(client)
    user = db.query(User).filter(User.email == "e@e.co").one()
    user.kyc_level = kyc
    user.date_of_birth = date(1995, 3, 4)
    user.gender = "female"
    if passed:
        db.add(
            KycRecord(
                user_id=user.id,
                verification_type="bvn",
                provider="dojah",
                provider_reference="KYC-BVN-apitest",
                status="success",
                tier_before=1,
                masked_id=masked,
            )
        )
    db.commit()
    return user, headers


async def _post(client, headers, bvn=BVN, **extra):
    return await client.post(f"{URL}/activate", json={"bvn": bvn, **extra}, headers=headers)


async def test_tier2_with_matching_last_two_and_dob_enqueues_account(client, db_session, enqueued):
    user, h = await _setup(client, db_session)
    r = await _post(client, h, address=ADDR)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "awaiting_bvn"
    assert BVN not in r.text
    db_session.refresh(user)
    assert user.bvn_bidx == blind_index(BVN)
    assert enqueued == [str(user.id)]


async def test_activation_available_flag(client, db_session, monkeypatch):
    user, h = await _setup(client, db_session)
    monkeypatch.setattr(anchor_rollout, "_DEFAULT_MODE", "public")
    body = (await client.get(URL, headers=h)).json()["data"]
    assert body["activation_available"] is True
    user.bvn_bidx = blind_index(BVN)
    db_session.commit()
    body = (await client.get(URL, headers=h)).json()["data"]
    assert body["activation_available"] is False


async def test_activation_available_false_for_tier1(client, db_session):
    _, h = await _setup(client, db_session, kyc=KycLevel.tier_1, passed=False)
    assert (await client.get(URL, headers=h)).json()["data"]["activation_available"] is False


async def test_tier1_rejected_uses_normal_bvn_step(client, db_session, enqueued):
    _, h = await _setup(client, db_session, kyc=KycLevel.tier_1, passed=False)
    r = await _post(client, h, address=ADDR)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "BVN_STEP_REQUIRED"
    assert enqueued == []


async def test_mismatch_last_two_422(client, db_session, enqueued):
    _, h = await _setup(client, db_session)
    r = await _post(client, h, WRONG, address=ADDR)
    assert r.status_code == 422
    d = r.json()["error"]
    assert d["code"] == "BVN_MISMATCH"
    assert d["message"] == "This BVN does not match the one you verified with."
    assert WRONG not in r.text and enqueued == []


async def test_no_passed_bvn_record_422(client, db_session):
    _, h = await _setup(client, db_session, passed=False)
    r = await _post(client, h, address=ADDR)
    assert r.status_code == 422 and r.json()["error"]["code"] == "BVN_MISMATCH"


async def test_bvn_in_use_409(client, db_session, enqueued):
    other = User(
        email="o@o.co", phone="+2348099999999", full_name="O", password_hash="x",
        bvn_bidx=blind_index(BVN), bvn_ciphertext=encrypt_pii(BVN),
    )  # fmt: skip
    db_session.add(other)
    db_session.commit()
    _, h = await _setup(client, db_session)
    r = await _post(client, h, address=ADDR)
    assert r.status_code == 409 and r.json()["error"]["code"] == "BVN_IN_USE"
    assert enqueued == []


async def test_already_has_bvn_409(client, db_session):
    user, h = await _setup(client, db_session)
    user.bvn_bidx = blind_index(BVN)
    user.bvn_ciphertext = encrypt_pii(BVN)
    db_session.commit()
    r = await _post(client, h, "33333333311", address=ADDR)
    assert r.status_code == 409
    d = r.json()["error"]
    assert d["code"] == "ALREADY_ACTIVATED" and d["message"] == "Your account is already active."


async def test_five_wrong_attempts_429(client, db_session):
    _, h = await _setup(client, db_session)
    for _ in range(5):
        r = await _post(client, h, WRONG, address=ADDR)
        assert r.status_code == 422
    r = await _post(client, h, BVN, address=ADDR)  # even the right BVN is refused now
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "ACTIVATION_ATTEMPTS_EXCEEDED"


async def test_gender_address_collected_when_missing(client, db_session, enqueued):
    user, h = await _setup(client, db_session)
    user.gender = None
    db_session.commit()
    r = await _post(client, h)
    assert r.status_code == 422
    d = r.json()["error"]
    assert d["code"] == "PROFILE_INCOMPLETE"
    assert d["details"]["fields"] == ["gender", "address"]
    r = await _post(client, h, gender="male", address=ADDR)
    assert r.status_code == 200
    assert enqueued == [str(user.id)]


async def test_never_logs_or_returns_bvn(client, db_session, caplog, enqueued):
    _, h = await _setup(client, db_session)
    with caplog.at_level(logging.DEBUG):
        bad = await _post(client, h, WRONG, address=ADDR)
        ok = await _post(client, h, address=ADDR)
        dup = await _post(client, h, address=ADDR)
    assert dup.status_code == 200
    for r in (bad, ok, dup):
        assert BVN not in r.text and WRONG not in r.text
    assert BVN not in caplog.text and WRONG not in caplog.text


async def test_gate_applies(client, db_session, monkeypatch, enqueued):
    _, h = await _setup(client, db_session)
    monkeypatch.setattr(anchor_rollout, "_DEFAULT_MODE", "staff")  # user not on the list
    r = await _post(client, h, address=ADDR)
    assert r.status_code == 409 and r.json()["error"]["code"] == "ANCHOR_DISABLED"
    assert enqueued == []
    body = (await client.get(URL, headers=h)).json()["data"]
    assert body == {"enabled": False}


async def test_invalid_bvn_shape_422(client, db_session):
    _, h = await _setup(client, db_session)
    r = await _post(client, h, "123")
    assert r.status_code == 422


async def test_invalid_bvn_is_not_echoed_in_validation_error(client, db_session):
    _, h = await _setup(client, db_session)
    r = await _post(client, h, "1234567890a")
    assert r.status_code == 422
    assert "1234567890a" not in r.text


async def test_same_bvn_retry_is_200_and_does_not_tick_counter(client, db_session, enqueued):
    _, h = await _setup(client, db_session)
    assert (await _post(client, h, address=ADDR)).status_code == 200
    for _ in range(6):
        r = await _post(client, h, address=ADDR)
        assert r.status_code == 200, r.text
        assert r.json()["data"]["status"] == "awaiting_bvn"


async def test_different_bvn_after_activation_still_409(client, db_session, enqueued):
    _, h = await _setup(client, db_session)
    assert (await _post(client, h, address=ADDR)).status_code == 200
    r = await _post(client, h, "33333333311", address=ADDR)
    assert r.status_code == 409 and r.json()["error"]["code"] == "ALREADY_ACTIVATED"


async def test_bvn_in_use_counts_toward_cap(client, db_session, enqueued):
    db_session.add(
        User(
            email="o@o.co", phone="+2348099999999", full_name="O", password_hash="x",
            bvn_bidx=blind_index(BVN), bvn_ciphertext=encrypt_pii(BVN),
        )  # fmt: skip
    )
    db_session.commit()
    _, h = await _setup(client, db_session)
    for _ in range(5):
        r = await _post(client, h, address=ADDR)
        assert r.status_code == 409 and r.json()["error"]["code"] == "BVN_IN_USE"
    r = await _post(client, h, address=ADDR)
    assert r.status_code == 429


async def test_cap_is_five_failures_not_five_attempts(client, db_session, enqueued):
    _, h = await _setup(client, db_session)
    for _ in range(4):
        assert (await _post(client, h, WRONG, address=ADDR)).status_code == 422
    assert (await _post(client, h, address=ADDR)).status_code == 200  # 5th attempt succeeds


async def test_profile_incomplete_does_not_use_an_attempt(client, db_session):
    user, h = await _setup(client, db_session)
    user.gender = None
    db_session.commit()
    for _ in range(7):
        assert (await _post(client, h)).status_code == 422
    r = await _post(client, h, gender="male", address=ADDR)
    assert r.status_code == 200


async def test_concurrent_wrong_attempts_cannot_exceed_cap(client, db_session):
    import asyncio

    _, h = await _setup(client, db_session)
    rs = await asyncio.gather(*[_post(client, h, WRONG, address=ADDR) for _ in range(8)])
    codes = sorted(r.status_code for r in rs)
    assert codes.count(422) == 5 and codes.count(429) == 3


async def test_redis_error_before_attempt_fails_closed(client, db_session, monkeypatch):
    _, h = await _setup(client, db_session)

    def down(*a, **k):
        raise ConnectionError("down")

    monkeypatch.setattr(FakeRedis, "pipeline", down)
    r = await _post(client, h, address=ADDR)
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "ACTIVATION_ATTEMPTS_EXCEEDED"


async def test_redis_error_releasing_slot_still_returns_the_earned_error(
    client, db_session, monkeypatch
):
    _, h = await _setup(client, db_session)
    async def boom(self, *a, **k):
        raise ConnectionError("down")

    # Reserve works; a later DECR fails. A failing attempt keeps its slot so no
    # DECR happens; a success whose release fails must still return 200.
    monkeypatch.setattr(FakeRedis, "decr", boom)
    r = await _post(client, h, address=ADDR)
    assert r.status_code == 200


async def test_activation_available_needs_two_trailing_digits(client, db_session, monkeypatch):
    monkeypatch.setattr(anchor_rollout, "_DEFAULT_MODE", "public")
    _, h = await _setup(client, db_session, masked="•••••••••••")
    assert (await client.get(URL, headers=h)).json()["data"]["activation_available"] is False


async def test_activation_available_false_without_passed_record(client, db_session, monkeypatch):
    monkeypatch.setattr(anchor_rollout, "_DEFAULT_MODE", "public")
    _, h = await _setup(client, db_session, passed=False)
    assert (await client.get(URL, headers=h)).json()["data"]["activation_available"] is False


async def test_already_activated_wrong_bvn_counts_toward_cap(client, db_session):
    """Security review of 8d54f77: 409 ALREADY_ACTIVATED for a different BVN
    keeps its slot, so it cannot confirm the stored BVN by unlimited guesses."""
    user, h = await _setup(client, db_session)
    user.bvn_bidx = blind_index(BVN)
    user.bvn_ciphertext = encrypt_pii(BVN)
    db_session.commit()
    for _ in range(5):
        r = await _post(client, h, WRONG, address=ADDR)
        assert r.status_code == 409
    r = await _post(client, h, WRONG, address=ADDR)
    assert r.status_code == 429


async def test_spent_l5_reentries_409_needs_support(client, db_session, enqueued):
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus

    user, h = await _setup(client, db_session)
    db_session.add(
        AnchorAccount(
            user_id=user.id, status=AnchorAccountStatus.kyc_rejected, bvn_source="l5", l5_reentries=3
        )
    )
    db_session.commit()
    r = await _post(client, h, address=ADDR)
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "ACTIVATION_NEEDS_SUPPORT"
    assert err["message"] == "We could not open your account. Please contact support."
    assert enqueued == []


async def test_terminal_l5_rejection_409_and_activation_unavailable(
    client, db_session, enqueued, monkeypatch
):
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus

    user, h = await _setup(client, db_session)
    monkeypatch.setattr(anchor_rollout, "_DEFAULT_MODE", "public")
    db_session.add(
        AnchorAccount(
            user_id=user.id,
            status=AnchorAccountStatus.kyc_rejected,
            bvn_source="l5",
            rejection_reason="Customer failed compliance screening",
        )
    )
    db_session.commit()
    body = (await client.get(URL, headers=h)).json()["data"]
    assert body["activation_available"] is False
    r = await _post(client, h, address=ADDR)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "ACTIVATION_NEEDS_SUPPORT"
    assert enqueued == []
