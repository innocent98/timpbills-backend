"""BiometricService — challenges, enroll, unlock, payment verify, revoke."""
import base64
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from fakeredis.aioredis import FakeRedis
from jose import jwt

from app.core.config import settings
from app.core.security import create_refresh_token, decode_token, hash_pin
from app.db.models.biometric_key import BiometricKey
from app.db.models.user import User
from app.services.biometric_crypto import build_message, load_public_key
from app.services.biometric_service import (
    BiometricNotEnrolled,
    BiometricService,
    ChallengeExpired,
    InvalidBiometricSignature,
)
from app.services.pin_service import InvalidPin, InvalidPinLoginToken, PinLocked, PinService
from app.services.token_store import RedisTokenStore
from tests.biometric_helpers import FakeDeviceKey

DEV_A = "dev_aaaaaaaaaaaaaaaa"
DEV_B = "dev_bbbbbbbbbbbbbbbb"
PIN = "1357"


def _make_user(db) -> User:
    suffix = uuid4().hex[:8]
    user = User(
        email=f"bio_{suffix}@test.co",
        phone=f"+234800{suffix[:7]}",
        full_name="Bio Test User",
        password_hash="irrelevant",
        pin_hash=hash_pin(PIN),
        referral_code=f"BIO{suffix[:4].upper()}",
        is_active=True,
    )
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
def svc(db_session, fake_redis):
    return BiometricService(
        db=db_session, redis=fake_redis,
        pin_service=PinService(db=db_session, redis=fake_redis),
    )


@pytest.fixture
def store(fake_redis):
    return RedisTokenStore(redis=fake_redis)


@pytest.fixture
def user(db_session):
    return _make_user(db_session)


async def _refresh_for(user, store) -> tuple[str, str]:
    jti = uuid4().hex
    token = create_refresh_token(
        subject=str(user.id), jti=jti, expires_in=timedelta(days=30),
    )
    await store.save(user_id=str(user.id), jti=jti, ttl_seconds=30 * 86400)
    return token, jti


def _sig(key, *, purpose, nonce, user, device):
    return key.sign(build_message(
        purpose=purpose, nonce=nonce, user_id=str(user.id), device_id=device))


async def _enroll(svc, user, key, device=DEV_A, pin=PIN):
    nonce = await svc.create_challenge(user_id=user.id, device_id=device, purpose="enroll")
    sig = _sig(key, purpose="enroll", nonce=nonce, user=user, device=device)
    return await svc.enroll(
        user=user, device_id=device, public_key_b64=key.public_b64, platform="ios",
        pin=pin, nonce=nonce, signature_b64=sig,
    )


async def _unlock(svc, store, user, key, refresh, device=DEV_A):
    nonce = await svc.create_challenge(user_id=user.id, device_id=device, purpose="unlock")
    sig = _sig(key, purpose="unlock", nonce=nonce, user=user, device=device)
    return await svc.unlock(
        refresh_token=refresh, device_id=device, nonce=nonce, signature_b64=sig,
        token_store=store,
    )


async def _pay(svc, user, key, device=DEV_A):
    nonce = await svc.create_challenge(user_id=user.id, device_id=device, purpose="pay")
    sig = _sig(key, purpose="pay", nonce=nonce, user=user, device=device)
    return await svc.verify_for_payment(
        user=user, device_id=device, nonce=nonce, signature_b64=sig)


@pytest.mark.asyncio
async def test_enroll_then_unlock_happy_path(svc, store, user, db_session):
    key = FakeDeviceKey()
    await _enroll(svc, user, key)
    refresh, jti = await _refresh_for(user, store)

    access, new_refresh, _ = await _unlock(svc, store, user, key, refresh)

    assert decode_token(access)["sub"] == str(user.id)
    new_payload = decode_token(new_refresh)
    assert new_payload["jti"] != jti
    assert await store.is_valid(user_id=str(user.id), jti=jti) is False
    assert await store.is_valid(user_id=str(user.id), jti=new_payload["jti"]) is True
    assert svc.get_key(user_id=user.id).last_used_at is not None


@pytest.mark.asyncio
async def test_enroll_wrong_pin_counts_toward_lockout(svc, fake_redis, user, db_session):
    key = FakeDeviceKey()
    with pytest.raises(InvalidPin):
        await _enroll(svc, user, key, pin="0000")
    assert int(await fake_redis.get(f"pin_attempts:{user.id}")) == 1
    assert svc.get_key(user_id=user.id) is None


@pytest.mark.asyncio
async def test_enroll_requires_proof_of_possession(svc, user):
    claimed, other = FakeDeviceKey(), FakeDeviceKey()
    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV_A, purpose="enroll")
    sig = _sig(other, purpose="enroll", nonce=nonce, user=user, device=DEV_A)
    with pytest.raises(InvalidBiometricSignature):
        await svc.enroll(
            user=user, device_id=DEV_A, public_key_b64=claimed.public_b64, platform="ios",
            pin=PIN, nonce=nonce, signature_b64=sig,
        )
    assert svc.get_key(user_id=user.id) is None


@pytest.mark.asyncio
async def test_enroll_stores_canonical_spki(svc, user):
    key = FakeDeviceKey()
    row = await _enroll(svc, user, key)
    canonical = base64.b64encode(
        load_public_key(key.public_b64).public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    ).decode()
    assert row.public_key == canonical


@pytest.mark.asyncio
async def test_second_device_replaces_first(svc, store, user):
    key_a, key_b = FakeDeviceKey(), FakeDeviceKey()
    await _enroll(svc, user, key_a, device=DEV_A)
    await _enroll(svc, user, key_b, device=DEV_B)
    refresh, _ = await _refresh_for(user, store)

    with pytest.raises(BiometricNotEnrolled):
        await _unlock(svc, store, user, key_a, refresh, device=DEV_A)

    refresh2, _ = await _refresh_for(user, store)
    access, _, _ = await _unlock(svc, store, user, key_b, refresh2, device=DEV_B)
    assert access


@pytest.mark.asyncio
async def test_challenge_single_use(svc, user):
    key = FakeDeviceKey()
    await _enroll(svc, user, key)
    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV_A, purpose="pay")
    sig = _sig(key, purpose="pay", nonce=nonce, user=user, device=DEV_A)
    await svc.verify_for_payment(user=user, device_id=DEV_A, nonce=nonce, signature_b64=sig)
    with pytest.raises(ChallengeExpired):
        await svc.verify_for_payment(user=user, device_id=DEV_A, nonce=nonce, signature_b64=sig)


@pytest.mark.asyncio
async def test_challenge_expires(svc, fake_redis, user):
    key = FakeDeviceKey()
    await _enroll(svc, user, key)
    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV_A, purpose="pay")
    sig = _sig(key, purpose="pay", nonce=nonce, user=user, device=DEV_A)
    await fake_redis.delete(f"bio_chal:{nonce}")
    with pytest.raises(ChallengeExpired):
        await svc.verify_for_payment(user=user, device_id=DEV_A, nonce=nonce, signature_b64=sig)


@pytest.mark.asyncio
async def test_bad_signature_burns_nonce(svc, user):
    key = FakeDeviceKey()
    await _enroll(svc, user, key)
    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV_A, purpose="pay")
    bad = _sig(FakeDeviceKey(), purpose="pay", nonce=nonce, user=user, device=DEV_A)
    good = _sig(key, purpose="pay", nonce=nonce, user=user, device=DEV_A)
    with pytest.raises(InvalidBiometricSignature):
        await svc.verify_for_payment(user=user, device_id=DEV_A, nonce=nonce, signature_b64=bad)
    with pytest.raises(ChallengeExpired):
        await svc.verify_for_payment(user=user, device_id=DEV_A, nonce=nonce, signature_b64=good)


@pytest.mark.asyncio
async def test_cross_purpose_rejected(svc, user):
    key = FakeDeviceKey()
    await _enroll(svc, user, key)
    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV_A, purpose="unlock")
    sig = _sig(key, purpose="unlock", nonce=nonce, user=user, device=DEV_A)
    with pytest.raises(ChallengeExpired):
        await svc.verify_for_payment(user=user, device_id=DEV_A, nonce=nonce, signature_b64=sig)


@pytest.mark.asyncio
async def test_challenge_device_mismatch_rejected(svc, user):
    key = FakeDeviceKey()
    await _enroll(svc, user, key, device=DEV_A)
    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV_B, purpose="pay")
    sig = _sig(key, purpose="pay", nonce=nonce, user=user, device=DEV_B)
    with pytest.raises(ChallengeExpired):
        await svc.verify_for_payment(user=user, device_id=DEV_A, nonce=nonce, signature_b64=sig)


@pytest.mark.asyncio
async def test_challenge_for_other_user_rejected(svc, user, db_session):
    other = _make_user(db_session)
    key_b = FakeDeviceKey()
    await _enroll(svc, other, key_b)
    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV_A, purpose="pay")
    sig = _sig(key_b, purpose="pay", nonce=nonce, user=user, device=DEV_A)
    with pytest.raises(ChallengeExpired):
        await svc.verify_for_payment(user=other, device_id=DEV_A, nonce=nonce, signature_b64=sig)


@pytest.mark.asyncio
async def test_lockout_blocks_unlock_and_verify(svc, store, fake_redis, user):
    key = FakeDeviceKey()
    await _enroll(svc, user, key)
    refresh, _ = await _refresh_for(user, store)
    await fake_redis.set(f"pin_locked:{user.id}", "1", ex=600)
    with pytest.raises(PinLocked):
        await _unlock(svc, store, user, key, refresh)
    with pytest.raises(PinLocked):
        await _pay(svc, user, key)


@pytest.mark.asyncio
async def test_bad_signatures_do_not_count(svc, fake_redis, user):
    key = FakeDeviceKey()
    await _enroll(svc, user, key)
    wrong = FakeDeviceKey()
    for _ in range(10):
        nonce = await svc.create_challenge(user_id=user.id, device_id=DEV_A, purpose="pay")
        sig = _sig(wrong, purpose="pay", nonce=nonce, user=user, device=DEV_A)
        with pytest.raises(InvalidBiometricSignature):
            await svc.verify_for_payment(
                user=user, device_id=DEV_A, nonce=nonce, signature_b64=sig)
    assert await fake_redis.get(f"pin_attempts:{user.id}") is None
    assert await fake_redis.exists(f"pin_locked:{user.id}") == 0


@pytest.mark.asyncio
async def test_unlock_honours_tokens_revoked_at(svc, store, user, db_session):
    key = FakeDeviceKey()
    await _enroll(svc, user, key)
    refresh, _ = await _refresh_for(user, store)
    user.tokens_revoked_at = datetime.now(UTC) + timedelta(seconds=5)
    db_session.commit()
    with pytest.raises(InvalidPinLoginToken):
        await _unlock(svc, store, user, key, refresh)


@pytest.mark.asyncio
async def test_unlock_replayed_refresh_revokes_all(svc, store, fake_redis, user, monkeypatch):
    monkeypatch.setattr(settings, "REFRESH_REUSE_GRACE_SECONDS", 0, raising=False)
    key = FakeDeviceKey()
    await _enroll(svc, user, key)
    refresh, jti = await _refresh_for(user, store)
    _, new_refresh, _ = await _unlock(svc, store, user, key, refresh)
    new_jti = decode_token(new_refresh)["jti"]
    await fake_redis.delete(f"refresh_grace:{user.id}:{jti}")  # outside grace window

    with pytest.raises(InvalidPinLoginToken):
        await _unlock(svc, store, user, key, refresh)
    assert await store.is_valid(user_id=str(user.id), jti=new_jti) is False
    assert await store.is_valid(user_id=str(user.id), jti=jti) is False


@pytest.mark.asyncio
async def test_verify_mints_money_ops_token(svc, user):
    key = FakeDeviceKey()
    await _enroll(svc, user, key)
    token = await _pay(svc, user, key)
    payload = jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"])
    assert payload["scope"] == "money-ops"
    assert payload["sub"] == str(user.id)
    assert payload["exp"] - payload["iat"] == 300


@pytest.mark.asyncio
async def test_revoke_is_idempotent(svc, user, db_session):
    await _enroll(svc, user, FakeDeviceKey())
    svc.revoke(user_id=user.id)
    svc.revoke(user_id=user.id)
    assert db_session.query(BiometricKey).filter_by(user_id=user.id).count() == 0


async def _rotated_within_grace(svc, store, user, key):
    """Enroll, unlock once (rotating the refresh), return the old refresh and
    the pair cached by that first rotation."""
    await _enroll(svc, user, key)
    refresh, _ = await _refresh_for(user, store)
    first_pair = await _unlock(svc, store, user, key, refresh)
    return refresh, first_pair


@pytest.mark.asyncio
async def test_unlock_grace_pair_returned_within_reuse_window(svc, store, user):
    key = FakeDeviceKey()
    refresh, first_pair = await _rotated_within_grace(svc, store, user, key)

    second_pair = await _unlock(svc, store, user, key, refresh)

    assert second_pair == first_pair


@pytest.mark.asyncio
async def test_unlock_grace_pair_requires_valid_signature(svc, store, user):
    key = FakeDeviceKey()
    refresh, first_pair = await _rotated_within_grace(svc, store, user, key)

    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV_A, purpose="unlock")
    bad = _sig(FakeDeviceKey(), purpose="unlock", nonce=nonce, user=user, device=DEV_A)
    with pytest.raises(InvalidBiometricSignature):
        await svc.unlock(
            refresh_token=refresh, device_id=DEV_A, nonce=nonce, signature_b64=bad,
            token_store=store,
        )


@pytest.mark.asyncio
async def test_unlock_grace_pair_blocked_by_pin_lockout(svc, store, fake_redis, user):
    key = FakeDeviceKey()
    refresh, _ = await _rotated_within_grace(svc, store, user, key)
    await fake_redis.set(f"pin_locked:{user.id}", "1", ex=600)

    with pytest.raises(PinLocked):
        await _unlock(svc, store, user, key, refresh)


@pytest.mark.asyncio
async def test_verify_fails_closed_when_key_revoked_concurrently(
    svc, user, db_session, monkeypatch
):
    from sqlalchemy.orm.exc import StaleDataError

    key = FakeDeviceKey()
    await _enroll(svc, user, key)
    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV_A, purpose="pay")
    sig = _sig(key, purpose="pay", nonce=nonce, user=user, device=DEV_A)

    def stale():
        raise StaleDataError("row vanished")

    monkeypatch.setattr(db_session, "commit", stale)
    with pytest.raises(BiometricNotEnrolled):
        await svc.verify_for_payment(
            user=user, device_id=DEV_A, nonce=nonce, signature_b64=sig)


@pytest.mark.asyncio
async def test_verify_propagates_non_stale_db_errors(
    svc, user, db_session, monkeypatch
):
    """Only a concurrent revoke (StaleDataError) maps to BiometricNotEnrolled;
    any other DB failure is an outage and must surface as a 5xx, not a 404."""
    from sqlalchemy.exc import OperationalError

    key = FakeDeviceKey()
    await _enroll(svc, user, key)
    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV_A, purpose="pay")
    sig = _sig(key, purpose="pay", nonce=nonce, user=user, device=DEV_A)

    def db_down():
        raise OperationalError("UPDATE biometric_keys", {}, Exception("conn lost"))

    monkeypatch.setattr(db_session, "commit", db_down)
    with pytest.raises(OperationalError):
        await svc.verify_for_payment(
            user=user, device_id=DEV_A, nonce=nonce, signature_b64=sig)


@pytest.mark.asyncio
async def test_enroll_sets_new_key_id_each_time(svc, user):
    first = await _enroll(svc, user, FakeDeviceKey())
    first_id, first_at = first.key_id, first.enrolled_at
    assert first_id is not None and first_at is not None
    second = await _enroll(svc, user, FakeDeviceKey())
    assert second.key_id != first_id
    assert second.enrolled_at >= first_at
    assert second.last_login_at is None


@pytest.mark.asyncio
async def test_unlock_returns_key_id(svc, store, user):
    key = FakeDeviceKey()
    row = await _enroll(svc, user, key)
    refresh, _ = await _refresh_for(user, store)
    result = await _unlock(svc, store, user, key, refresh)
    assert len(result) == 3
    assert result[2] == row.key_id


@pytest.mark.asyncio
async def test_status_for_device(svc, user):
    assert svc.status_for_device(user_id=user.id, device_id=DEV_A) is None
    row = await _enroll(svc, user, FakeDeviceKey())
    assert svc.status_for_device(user_id=user.id, device_id=DEV_A) == row.key_id
    assert svc.status_for_device(user_id=user.id, device_id=DEV_B) is None
