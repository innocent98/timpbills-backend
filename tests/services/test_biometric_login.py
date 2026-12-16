"""BiometricService passwordless login (spec 6.3) + first-pay PIN block (L4b)."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis

from app.core.security import create_refresh_token, decode_token, hash_pin
from app.db.models.biometric_key import BiometricKey
from app.db.models.user import User
from app.integrations.email.fake import FakeEmailClient
from app.integrations.termii.fake import FakeTermiiClient
from app.services.auth_service import AuthService
from app.services.biometric_crypto import build_message, build_message_v2
from app.services.biometric_service import (
    BiometricNotEnrolled,
    BiometricPaused,
    BiometricService,
    ChallengeExpired,
    InvalidBiometricSignature,
    PinRequired,
)
from app.services.biometric_revocation import delete_biometric_key
from app.services.pin_service import AccountDisabled, PinLocked, PinService
from app.services.token_store import RedisTokenStore
from tests.biometric_helpers import FakeDeviceKey

DEV_A = "dev_aaaaaaaaaaaaaaaa"
DEV_B = "dev_bbbbbbbbbbbbbbbb"
PIN = "1357"


def _make_user(db, **overrides) -> User:
    suffix = uuid4().hex[:8]
    fields = {
        "email": f"biol_{suffix}@test.co",
        "phone": f"+234800{suffix[:7]}",
        "full_name": "Bio Login User",
        "password_hash": "irrelevant",
        "pin_hash": hash_pin(PIN),
        "referral_code": f"BIL{suffix[:4].upper()}",
        "is_active": True,
        "email_verified": True,
        "is_phone_verified": True,
    }
    fields.update(overrides)
    user = User(**fields)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@pytest_asyncio.fixture
async def fake_redis():
    r = FakeRedis(decode_responses=True)
    yield r
    await r.aclose()


@pytest.fixture
def pin(db_session, fake_redis):
    return PinService(db=db_session, redis=fake_redis)


@pytest.fixture
def svc(db_session, fake_redis, pin):
    return BiometricService(db=db_session, redis=fake_redis, pin_service=pin)


@pytest.fixture
def store(fake_redis):
    return RedisTokenStore(redis=fake_redis)


@pytest.fixture
def auth(db_session, store, fake_redis):
    return AuthService(
        db=db_session,
        sms=FakeTermiiClient(),
        email=FakeEmailClient(),
        token_store=store,
        redis=fake_redis,
    )


@pytest.fixture
def user(db_session):
    return _make_user(db_session)


async def _enroll(svc, user, key, device=DEV_A) -> BiometricKey:
    nonce = await svc.create_challenge(user_id=user.id, device_id=device, purpose="enroll")
    sig = key.sign(
        build_message(purpose="enroll", nonce=nonce, user_id=str(user.id), device_id=device)
    )
    return await svc.enroll(
        user=user,
        device_id=device,
        public_key_b64=key.public_b64,
        platform="ios",
        pin=PIN,
        nonce=nonce,
        signature_b64=sig,
    )


async def _login(svc, auth, store, key, key_id, device=DEV_A, *, sign_v2=True, nonce=None):
    if nonce is None:
        nonce = await svc.create_login_challenge(key_id=key_id, device_id=device)
    if sign_v2:
        msg = build_message_v2(nonce=nonce, key_id=str(key_id), device_id=device)
    else:
        msg = b"wrong message"
    return await svc.login(
        key_id=key_id,
        device_id=device,
        nonce=nonce,
        signature_b64=key.sign(msg),
        auth_service=auth,
        token_store=store,
    )


async def _enrolled(svc, user):
    key = FakeDeviceKey()
    row = await _enroll(svc, user, key)
    return key, row.key_id


def _age(db, row, days):
    ts = datetime.now(UTC) - timedelta(days=days)
    row.enrolled_at = ts
    row.last_used_at = ts
    row.last_login_at = ts
    db.commit()


@pytest.mark.asyncio
async def test_login_happy_path_issues_saved_pair(svc, auth, store, user, fake_redis, db_session):
    key, kid = await _enrolled(svc, user)
    resp, row = await _login(svc, auth, store, key, kid)
    assert resp.next_action == "tokens_issued"
    jti = decode_token(resp.tokens.refresh_token)["jti"]
    assert await store.is_valid(user_id=str(user.id), jti=jti) is True
    assert row is not None and row.last_login_at is not None
    assert svc.get_key(user_id=user.id).last_used_at is not None
    bsid = decode_token(resp.tokens.access_token)["bsid"]
    assert decode_token(resp.tokens.refresh_token)["bsid"] == bsid
    # Fail closed: login sets no per-session key; the bsid alone means "blocked".
    assert [k async for k in fake_redis.scan_iter(match="bio_pay_*")] == []


@pytest.mark.asyncio
async def test_challenge_single_use(svc, auth, store, user):
    key, kid = await _enrolled(svc, user)
    nonce = await svc.create_login_challenge(key_id=kid, device_id=DEV_A)
    await _login(svc, auth, store, key, kid, nonce=nonce)
    with pytest.raises(ChallengeExpired):
        await _login(svc, auth, store, key, kid, nonce=nonce)


@pytest.mark.asyncio
async def test_challenge_expired(svc, auth, store, user, fake_redis):
    key, kid = await _enrolled(svc, user)
    nonce = await svc.create_login_challenge(key_id=kid, device_id=DEV_A)
    await fake_redis.delete(f"bio_chal:{nonce}")
    with pytest.raises(ChallengeExpired):
        await _login(svc, auth, store, key, kid, nonce=nonce)


@pytest.mark.asyncio
async def test_concurrent_logins_one_nonce_one_session(svc, auth, store, user):
    key, kid = await _enrolled(svc, user)
    nonce = await svc.create_login_challenge(key_id=kid, device_id=DEV_A)
    results = await asyncio.gather(
        _login(svc, auth, store, key, kid, nonce=nonce),
        _login(svc, auth, store, key, kid, nonce=nonce),
        return_exceptions=True,
    )
    ok = [r for r in results if not isinstance(r, Exception)]
    bad = [r for r in results if isinstance(r, Exception)]
    assert len(ok) == 1 and len(bad) == 1
    assert isinstance(bad[0], ChallengeExpired)


@pytest.mark.asyncio
async def test_v1_signature_rejected_on_login(svc, auth, store, user):
    key, kid = await _enrolled(svc, user)
    nonce = await svc.create_login_challenge(key_id=kid, device_id=DEV_A)
    v1 = build_message(purpose="unlock", nonce=nonce, user_id=str(user.id), device_id=DEV_A)
    with pytest.raises(InvalidBiometricSignature):
        await svc.login(
            key_id=kid,
            device_id=DEV_A,
            nonce=nonce,
            signature_b64=key.sign(v1),
            auth_service=auth,
            token_store=store,
        )


@pytest.mark.asyncio
async def test_login_signature_rejected_on_unlock_and_pay(svc, user):
    key, kid = await _enrolled(svc, user)
    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV_A, purpose="pay")
    v2 = build_message_v2(nonce=nonce, key_id=str(kid), device_id=DEV_A)
    with pytest.raises(InvalidBiometricSignature):
        await svc.verify_for_payment(
            user=user, device_id=DEV_A, nonce=nonce, signature_b64=key.sign(v2)
        )


@pytest.mark.asyncio
async def test_key_id_device_mismatch_not_enrolled(svc, user):
    _key, kid = await _enrolled(svc, user)
    with pytest.raises(BiometricNotEnrolled):
        await svc.create_login_challenge(key_id=kid, device_id=DEV_B)
    with pytest.raises(BiometricNotEnrolled):
        await svc.create_login_challenge(key_id=uuid4(), device_id=DEV_A)


@pytest.mark.asyncio
async def test_old_key_id_after_reenrol_not_enrolled(svc, user):
    _k1, old = await _enrolled(svc, user)
    _k2, new = await _enrolled(svc, user)
    assert old != new
    with pytest.raises(BiometricNotEnrolled):
        await svc.create_login_challenge(key_id=old, device_id=DEV_A)
    assert await svc.create_login_challenge(key_id=new, device_id=DEV_A)


@pytest.mark.asyncio
async def test_uppercase_key_id_finds_row_and_canonical_message_verifies(svc, auth, store, user):
    key, kid = await _enrolled(svc, user)
    upper = UUID(str(kid).upper())
    nonce = await svc.create_login_challenge(key_id=upper, device_id=DEV_A)
    msg = build_message_v2(nonce=nonce, key_id=str(kid), device_id=DEV_A)
    resp, _ = await svc.login(
        key_id=upper,
        device_id=DEV_A,
        nonce=nonce,
        signature_b64=key.sign(msg),
        auth_service=auth,
        token_store=store,
    )
    assert resp.next_action == "tokens_issued"


@pytest.mark.asyncio
async def test_concurrent_reenrol_after_verify_revokes_new_jti(
    svc, auth, store, user, monkeypatch, db_session
):
    key, kid = await _enrolled(svc, user)
    real = auth.login_gates
    captured = {}

    async def gates(u, *a):
        resp, jti = await real(u, *a)
        captured["jti"] = jti
        await _enroll(svc, user, FakeDeviceKey())  # re-enrol mid flow
        return resp, jti

    monkeypatch.setattr(auth, "login_gates", gates)
    with pytest.raises(BiometricNotEnrolled):
        await _login(svc, auth, store, key, kid)
    assert captured["jti"]
    assert await store.is_valid(user_id=str(user.id), jti=captured["jti"]) is False


@pytest.mark.asyncio
async def test_tokens_revoked_at_moved_after_save_revokes_new_jti(
    svc, auth, store, user, monkeypatch, db_session
):
    key, kid = await _enrolled(svc, user)
    real = auth.login_gates
    captured = {}

    async def gates(u, *a):
        resp, jti = await real(u, *a)
        captured["jti"] = jti
        db_session.query(User).filter(User.id == user.id).update(
            {"tokens_revoked_at": datetime.now(UTC) + timedelta(seconds=5)}
        )
        db_session.commit()
        return resp, jti

    monkeypatch.setattr(auth, "login_gates", gates)
    with pytest.raises(BiometricNotEnrolled):
        await _login(svc, auth, store, key, kid)
    assert await store.is_valid(user_id=str(user.id), jti=captured["jti"]) is False


async def _bad_login(svc, auth, store, key, kid):
    with pytest.raises(InvalidBiometricSignature):
        await _login(svc, auth, store, key, kid, sign_v2=False)


@pytest.mark.asyncio
async def test_five_bad_signatures_pause_four_do_not(svc, auth, store, user):
    key, kid = await _enrolled(svc, user)
    for _ in range(4):
        await _bad_login(svc, auth, store, key, kid)
    assert await svc.create_login_challenge(key_id=kid, device_id=DEV_A)
    await _bad_login(svc, auth, store, key, kid)  # 5th
    with pytest.raises(BiometricPaused):
        await svc.create_login_challenge(key_id=kid, device_id=DEV_A)


@pytest.mark.asyncio
async def test_paused_login_rejected_even_with_valid_nonce(svc, auth, store, user, fake_redis):
    key, kid = await _enrolled(svc, user)
    nonce = await svc.create_login_challenge(key_id=kid, device_id=DEV_A)
    await fake_redis.set(f"bio_login_paused:{kid}", "1", ex=1800)
    with pytest.raises(BiometricPaused):
        await _login(svc, auth, store, key, kid, nonce=nonce)


@pytest.mark.asyncio
async def test_pause_sets_ttl_and_expires(svc, auth, store, user, fake_redis):
    key, kid = await _enrolled(svc, user)
    for _ in range(5):
        await _bad_login(svc, auth, store, key, kid)
    assert 1700 < await fake_redis.ttl(f"bio_login_paused:{kid}") <= 1800
    assert await fake_redis.exists(f"bio_login_fail:{kid}") == 0
    await fake_redis.delete(f"bio_login_paused:{kid}")  # TTL elapsed
    assert await svc.create_login_challenge(key_id=kid, device_id=DEV_A)


@pytest.mark.asyncio
async def test_fail_counter_ttl_set_on_first_failure(svc, auth, store, user, fake_redis):
    key, kid = await _enrolled(svc, user)
    await _bad_login(svc, auth, store, key, kid)
    assert 1700 < await fake_redis.ttl(f"bio_login_fail:{kid}") <= 1800


@pytest.mark.asyncio
async def test_bad_signatures_do_not_touch_pin_counter(svc, auth, store, user, fake_redis):
    key, kid = await _enrolled(svc, user)
    for _ in range(3):
        await _bad_login(svc, auth, store, key, kid)
    assert await fake_redis.get(f"pin_attempts:{user.id}") is None


@pytest.mark.asyncio
async def test_bad_signature_issues_no_tokens_and_no_block(svc, auth, store, user, fake_redis):
    key, kid = await _enrolled(svc, user)
    await _bad_login(svc, auth, store, key, kid)
    assert [k async for k in fake_redis.scan_iter(match="bio_pay_block:*")] == []
    assert svc.get_key(user_id=user.id).last_login_at is None


@pytest.mark.asyncio
async def test_pin_lock_blocks_challenge_and_login(svc, auth, store, user, fake_redis):
    key, kid = await _enrolled(svc, user)
    nonce = await svc.create_login_challenge(key_id=kid, device_id=DEV_A)
    await fake_redis.set(f"pin_locked:{user.id}", "1", ex=1800)
    with pytest.raises(PinLocked):
        await svc.create_login_challenge(key_id=kid, device_id=DEV_A)
    with pytest.raises(PinLocked):
        await _login(svc, auth, store, key, kid, nonce=nonce)


@pytest.mark.asyncio
async def test_inactive_user_account_disabled(svc, auth, store, user, db_session):
    key, kid = await _enrolled(svc, user)
    nonce = await svc.create_login_challenge(key_id=kid, device_id=DEV_A)
    user.is_active = False
    db_session.commit()
    with pytest.raises(AccountDisabled):
        await svc.create_login_challenge(key_id=kid, device_id=DEV_A)
    with pytest.raises(AccountDisabled):
        await _login(svc, auth, store, key, kid, nonce=nonce)


@pytest.mark.asyncio
async def test_deleted_user_account_disabled(svc, auth, store, user, db_session):
    key, kid = await _enrolled(svc, user)
    user.deleted_at = datetime.now(UTC)
    db_session.commit()
    with pytest.raises(AccountDisabled):
        await svc.create_login_challenge(key_id=kid, device_id=DEV_A)


@pytest.mark.asyncio
async def test_unverified_email_routes_next_action_no_tokens_and_sets_unbound_block(
    svc, db_session, auth, store, fake_redis
):
    user = _make_user(db_session, email_verified=False)
    key, kid = await _enrolled(svc, user)
    resp, row = await _login(svc, auth, store, key, kid)
    assert resp.next_action == "email_verification_required"
    assert resp.tokens is None
    assert row is None
    # Gate-routed: no bsid exists, so only the unbound per-user block is set.
    assert [k async for k in fake_redis.scan_iter(match="bio_pay_block:*")] == [
        f"bio_pay_block:{user.id}"
    ]
    assert svc.get_key(user_id=user.id).last_login_at is None


@pytest.mark.asyncio
async def test_inactive_30_days_deletes_key(svc, auth, store, user, db_session):
    key, kid = await _enrolled(svc, user)
    _age(db_session, svc.get_key(user_id=user.id), 31)
    with pytest.raises(BiometricNotEnrolled):
        await svc.create_login_challenge(key_id=kid, device_id=DEV_A)
    assert svc.get_key(user_id=user.id) is None


@pytest.mark.asyncio
async def test_inactive_30_days_deletes_key_on_login_too(svc, auth, store, user, db_session):
    key, kid = await _enrolled(svc, user)
    nonce = await svc.create_login_challenge(key_id=kid, device_id=DEV_A)
    _age(db_session, svc.get_key(user_id=user.id), 31)
    with pytest.raises(BiometricNotEnrolled):
        await _login(svc, auth, store, key, kid, nonce=nonce)
    assert svc.get_key(user_id=user.id) is None


@pytest.mark.asyncio
async def test_29_days_still_works(svc, auth, store, user, db_session):
    key, kid = await _enrolled(svc, user)
    _age(db_session, svc.get_key(user_id=user.id), 29)
    resp, _ = await _login(svc, auth, store, key, kid)
    assert resp.next_action == "tokens_issued"


@pytest.mark.asyncio
async def test_recent_login_keeps_old_enrolment_alive(svc, auth, store, user, db_session):
    key, kid = await _enrolled(svc, user)
    row = svc.get_key(user_id=user.id)
    _age(db_session, row, 90)
    row.last_login_at = datetime.now(UTC) - timedelta(days=2)
    db_session.commit()
    resp, _ = await _login(svc, auth, store, key, kid)
    assert resp.next_action == "tokens_issued"


@pytest.mark.asyncio
async def test_l10_stale_key_enrolled_before_revocation_deleted(svc, auth, store, user, db_session):
    key, kid = await _enrolled(svc, user)
    nonce = await svc.create_login_challenge(key_id=kid, device_id=DEV_A)
    user.tokens_revoked_at = datetime.now(UTC) + timedelta(seconds=30)
    db_session.commit()
    with pytest.raises(BiometricNotEnrolled):
        await _login(svc, auth, store, key, kid, nonce=nonce)
    assert svc.get_key(user_id=user.id) is None


@pytest.mark.asyncio
async def test_pay_blocked_until_pin(svc, auth, store, pin, user):
    key, kid = await _enrolled(svc, user)
    resp, _ = await _login(svc, auth, store, key, kid)
    bsid = decode_token(resp.tokens.access_token)["bsid"]

    async def pay():
        nonce = await svc.create_challenge(user_id=user.id, device_id=DEV_A, purpose="pay")
        sig = key.sign(
            build_message(purpose="pay", nonce=nonce, user_id=str(user.id), device_id=DEV_A)
        )
        return await svc.verify_for_payment(
            user=user, device_id=DEV_A, nonce=nonce, signature_b64=sig, bsid=bsid
        )

    with pytest.raises(PinRequired):
        await pay()
    await pin.verify_async(user_id=user.id, pin=PIN, bsid=bsid)
    assert await pay()


@pytest.mark.asyncio
async def test_pin_required_does_not_burn_nonce(svc, auth, store, user, fake_redis):
    key, kid = await _enrolled(svc, user)
    resp, _ = await _login(svc, auth, store, key, kid)
    bsid = decode_token(resp.tokens.access_token)["bsid"]
    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV_A, purpose="pay")
    sig = key.sign(build_message(purpose="pay", nonce=nonce, user_id=str(user.id), device_id=DEV_A))
    with pytest.raises(PinRequired):
        await svc.verify_for_payment(
            user=user, device_id=DEV_A, nonce=nonce, signature_b64=sig, bsid=bsid
        )
    assert await fake_redis.exists(f"bio_chal:{nonce}") == 1


@pytest.mark.asyncio
async def test_pin_login_sets_session_ok_marker(svc, auth, store, pin, user, fake_redis):
    key, kid = await _enrolled(svc, user)
    resp, _ = await _login(svc, auth, store, key, kid)
    bsid = decode_token(resp.tokens.access_token)["bsid"]
    assert await fake_redis.exists(f"bio_pay_ok:{user.id}:{bsid}") == 0
    await pin.pin_login(refresh_token=resp.tokens.refresh_token, pin=PIN, token_store=store)
    assert await fake_redis.exists(f"bio_pay_ok:{user.id}:{bsid}") == 1


async def _refresh(user, store):
    jti = uuid4().hex
    tok = create_refresh_token(subject=str(user.id), jti=jti, expires_in=timedelta(days=30))
    await store.save(user_id=str(user.id), jti=jti, ttl_seconds=30 * 86400)
    return tok


@pytest.mark.asyncio
async def test_login_v2_signature_rejected_on_unlock(svc, store, user):
    key, kid = await _enrolled(svc, user)
    refresh = await _refresh(user, store)
    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV_A, purpose="unlock")
    v2 = build_message_v2(nonce=nonce, key_id=str(kid), device_id=DEV_A)
    with pytest.raises(InvalidBiometricSignature):
        await svc.unlock(
            refresh_token=refresh,
            device_id=DEV_A,
            nonce=nonce,
            signature_b64=key.sign(v2),
            token_store=store,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose", ["pay", "unlock"])
async def test_v1_nonce_rejected_by_login(svc, auth, store, user, purpose):
    key, kid = await _enrolled(svc, user)
    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV_A, purpose=purpose)
    with pytest.raises(ChallengeExpired):
        await _login(svc, auth, store, key, kid, nonce=nonce)


@pytest.mark.asyncio
async def test_login_nonce_rejected_by_unlock_and_pay(svc, store, user):
    key, kid = await _enrolled(svc, user)
    refresh = await _refresh(user, store)
    n1 = await svc.create_login_challenge(key_id=kid, device_id=DEV_A)
    with pytest.raises(ChallengeExpired):
        await svc.unlock(
            refresh_token=refresh,
            device_id=DEV_A,
            nonce=n1,
            signature_b64=key.sign(b"x"),
            token_store=store,
        )
    n2 = await svc.create_login_challenge(key_id=kid, device_id=DEV_A)
    with pytest.raises(ChallengeExpired):
        await svc.verify_for_payment(
            user=user, device_id=DEV_A, nonce=n2, signature_b64=key.sign(b"x")
        )


@pytest.mark.asyncio
async def test_row_deleted_mid_flow_revokes_new_jti(
    svc, auth, store, user, monkeypatch, db_session
):
    key, kid = await _enrolled(svc, user)
    real = auth.login_gates
    captured = {}

    async def gates(u, *a):
        resp, jti = await real(u, *a)
        captured["jti"] = jti
        delete_biometric_key(db_session, user.id)
        db_session.commit()
        return resp, jti

    monkeypatch.setattr(auth, "login_gates", gates)
    with pytest.raises(BiometricNotEnrolled):
        await _login(svc, auth, store, key, kid)
    assert captured["jti"]
    assert await store.is_valid(user_id=str(user.id), jti=captured["jti"]) is False


@pytest.mark.asyncio
async def test_row_deleted_after_update_revokes_new_jti(
    svc, auth, store, user, monkeypatch, db_session
):
    """Covers the final re-query (fresh is None) path."""
    key, kid = await _enrolled(svc, user)
    real_resolve = svc.resolve_login_key
    calls = {"n": 0}

    def resolve(*, key_id, device_id):
        calls["n"] += 1
        if calls["n"] == 2:  # the post-commit re-query
            delete_biometric_key(db_session, user.id)
            db_session.commit()
        return real_resolve(key_id=key_id, device_id=device_id)

    real_gates = auth.login_gates
    captured = {}

    async def gates(u, *a):
        resp, jti = await real_gates(u, *a)
        captured["jti"] = jti
        return resp, jti

    monkeypatch.setattr(auth, "login_gates", gates)
    nonce = await svc.create_login_challenge(key_id=kid, device_id=DEV_A)
    monkeypatch.setattr(svc, "resolve_login_key", resolve)
    with pytest.raises(BiometricNotEnrolled):
        await _login(svc, auth, store, key, kid, nonce=nonce)
    assert calls["n"] == 2
    assert captured["jti"]
    assert await store.is_valid(user_id=str(user.id), jti=captured["jti"]) is False


@pytest.mark.asyncio
async def test_expire_row_deletes_only_the_expired_row(svc, auth, store, user, db_session):
    key, kid = await _enrolled(svc, user)
    stale = svc.get_key(user_id=user.id)
    _age(db_session, stale, 31)
    # A re-enroll replaced the row (new key_id) after the stale row was loaded.
    stale_snapshot = BiometricKey(id=stale.id, user_id=user.id, key_id=uuid4())
    svc._expire_row(stale_snapshot)
    assert svc.get_key(user_id=user.id) is not None


@pytest.mark.asyncio
async def test_fail_counter_has_ttl_from_first_failure(svc, auth, store, user, fake_redis):
    key, kid = await _enrolled(svc, user)
    await _bad_login(svc, auth, store, key, kid)
    fail_key = f"bio_login_fail:{kid}"
    assert await fake_redis.get(fail_key) == "1"
    assert 0 < await fake_redis.ttl(fail_key) <= 1800
