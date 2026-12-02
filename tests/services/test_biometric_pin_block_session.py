"""The first-payment PIN block is bound to the biometric sign-in session (bsid)."""

from uuid import uuid4

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis

from app.core.config import settings
from app.core.redis_keys import bio_pay_ok_key
from app.core.security import create_access_token, create_refresh_token, decode_token, hash_pin
from app.db.models.user import User
from app.integrations.email.fake import FakeEmailClient
from app.integrations.termii.fake import FakeTermiiClient
from app.services.auth_service import AuthService
from app.services.biometric_crypto import build_message, build_message_v2
from app.services.biometric_service import BiometricService, PinRequired
from app.services.pin_service import REFRESH_TOKEN_TTL_DAYS, PinService
from app.services.token_store import RedisTokenStore
from tests.biometric_helpers import FakeDeviceKey

DEV = "dev_aaaaaaaaaaaaaaaa"
PIN = "1357"


@pytest_asyncio.fixture
async def fake_redis():
    r = FakeRedis(decode_responses=True)
    yield r
    await r.aclose()


@pytest.fixture
def user(db_session):
    s = uuid4().hex[:8]
    u = User(
        email=f"bsid_{s}@test.co",
        phone=f"+234801{s[:7]}",
        full_name="Bsid User",
        password_hash="irrelevant",
        pin_hash=hash_pin(PIN),
        referral_code=f"BS{s[:5].upper()}",
        is_active=True,
        email_verified=True,
        is_phone_verified=True,
    )
    db_session.add(u)
    db_session.commit()
    db_session.refresh(u)
    return u


@pytest.fixture
def store(fake_redis):
    return RedisTokenStore(redis=fake_redis)


@pytest.fixture
def pin(db_session, fake_redis):
    return PinService(db=db_session, redis=fake_redis)


@pytest.fixture
def svc(db_session, fake_redis, pin):
    return BiometricService(db=db_session, redis=fake_redis, pin_service=pin)


@pytest.fixture
def auth(db_session, store, fake_redis):
    return AuthService(
        db=db_session,
        sms=FakeTermiiClient(),
        email=FakeEmailClient(),
        token_store=store,
        redis=fake_redis,
    )


async def _bio_login(svc, auth, store, user):
    key = FakeDeviceKey()
    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV, purpose="enroll")
    row = await svc.enroll(
        user=user,
        device_id=DEV,
        public_key_b64=key.public_b64,
        platform="ios",
        pin=PIN,
        nonce=nonce,
        signature_b64=key.sign(
            build_message(purpose="enroll", nonce=nonce, user_id=str(user.id), device_id=DEV)
        ),
    )
    nonce = await svc.create_login_challenge(key_id=row.key_id, device_id=DEV)
    resp, _ = await svc.login(
        key_id=row.key_id,
        device_id=DEV,
        nonce=nonce,
        signature_b64=key.sign(
            build_message_v2(nonce=nonce, key_id=str(row.key_id), device_id=DEV)
        ),
        auth_service=auth,
        token_store=store,
    )
    return key, resp.tokens


async def _pay(svc, key, user, bsid):
    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV, purpose="pay")
    sig = key.sign(build_message(purpose="pay", nonce=nonce, user_id=str(user.id), device_id=DEV))
    return await svc.verify_for_payment(
        user=user, device_id=DEV, nonce=nonce, signature_b64=sig, bsid=bsid
    )


@pytest.mark.asyncio
async def test_login_stamps_one_bsid_on_both_tokens_and_sets_no_key(
    svc, auth, store, user, fake_redis
):
    _, tokens = await _bio_login(svc, auth, store, user)
    bsid = decode_token(tokens.access_token)["bsid"]
    assert len(bsid) == 32
    assert decode_token(tokens.refresh_token)["bsid"] == bsid
    # Fail closed: login sets no key at all; the bsid alone means "blocked".
    assert [k async for k in fake_redis.scan_iter(match="bio_pay_*")] == []


@pytest.mark.asyncio
async def test_password_style_pair_has_no_bsid(auth, user):
    tokens = (await auth.login_gates(user))[0].tokens
    assert "bsid" not in decode_token(tokens.access_token)
    assert "bsid" not in decode_token(tokens.refresh_token)


@pytest.mark.asyncio
async def test_verify_async_without_or_with_other_bsid_marks_only_that_session(
    svc, auth, store, pin, user, fake_redis
):
    _, tokens = await _bio_login(svc, auth, store, user)
    bsid = decode_token(tokens.access_token)["bsid"]
    await pin.verify_async(user_id=user.id, pin=PIN)
    await pin.verify_async(user_id=user.id, pin=PIN, bsid="f" * 32)
    assert await fake_redis.exists(bio_pay_ok_key(user.id, bsid)) == 0
    assert await fake_redis.exists(bio_pay_ok_key(user.id, "f" * 32)) == 1
    await pin.verify_async(user_id=user.id, pin=PIN, bsid=bsid)
    assert await fake_redis.exists(bio_pay_ok_key(user.id, bsid)) == 1


@pytest.mark.asyncio
async def test_pay_without_bsid_is_not_blocked_and_with_bsid_is(svc, auth, store, user):
    key, tokens = await _bio_login(svc, auth, store, user)
    bsid = decode_token(tokens.access_token)["bsid"]
    with pytest.raises(PinRequired):
        await _pay(svc, key, user, bsid)
    assert await _pay(svc, key, user, None)  # a session without bsid is never blocked


@pytest.mark.asyncio
async def test_refresh_rotation_copies_bsid(svc, auth, store, user):
    _, tokens = await _bio_login(svc, auth, store, user)
    bsid = decode_token(tokens.access_token)["bsid"]
    rotated = await auth.refresh(tokens.refresh_token)
    assert decode_token(rotated.access_token)["bsid"] == bsid
    assert decode_token(rotated.refresh_token)["bsid"] == bsid
    again = await auth.refresh(rotated.refresh_token)
    assert decode_token(again.refresh_token)["bsid"] == bsid


@pytest.mark.asyncio
async def test_refresh_grace_pair_keeps_bsid(svc, auth, store, user, monkeypatch):
    monkeypatch.setattr(settings, "REFRESH_REUSE_GRACE_SECONDS", 30)
    _, tokens = await _bio_login(svc, auth, store, user)
    bsid = decode_token(tokens.access_token)["bsid"]
    first = await auth.refresh(tokens.refresh_token)
    replay = await auth.refresh(tokens.refresh_token)  # inside the grace window
    assert replay.refresh_token == first.refresh_token
    assert decode_token(replay.access_token)["bsid"] == bsid
    assert decode_token(replay.refresh_token)["bsid"] == bsid


@pytest.mark.asyncio
async def test_pin_login_grace_path_marks_by_refresh_bsid_and_keeps_it(
    svc, auth, store, pin, user, fake_redis, monkeypatch
):
    monkeypatch.setattr(settings, "REFRESH_REUSE_GRACE_SECONDS", 30)
    _, tokens = await _bio_login(svc, auth, store, user)
    bsid = decode_token(tokens.access_token)["bsid"]
    first = await auth.refresh(tokens.refresh_token)  # rotates; old jti now in grace
    access, refresh = await pin.pin_login(
        refresh_token=tokens.refresh_token, pin=PIN, token_store=store
    )
    assert refresh == first.refresh_token
    assert decode_token(access)["bsid"] == bsid
    assert await fake_redis.exists(bio_pay_ok_key(user.id, bsid)) == 1


@pytest.mark.asyncio
async def test_pin_login_without_bsid_refresh_marks_nothing(
    svc, auth, store, pin, user, fake_redis
):
    _, tokens = await _bio_login(svc, auth, store, user)
    bsid = decode_token(tokens.access_token)["bsid"]
    jti = uuid4().hex
    plain = create_refresh_token(subject=str(user.id), jti=jti)
    await store.save(user_id=str(user.id), jti=jti, ttl_seconds=3600)
    access, refresh = await pin.pin_login(refresh_token=plain, pin=PIN, token_store=store)
    assert "bsid" not in decode_token(access) and "bsid" not in decode_token(refresh)
    assert await fake_redis.exists(bio_pay_ok_key(user.id, bsid)) == 0


@pytest.mark.asyncio
async def test_gate_routed_login_sets_only_unbound_block(
    db_session, svc, auth, store, user, fake_redis
):
    key, _ = await _bio_login(svc, auth, store, user)
    user.email_verified = False
    db_session.commit()
    await fake_redis.flushall()
    nonce = await svc.create_login_challenge(
        key_id=svc.get_key(user_id=user.id).key_id, device_id=DEV
    )
    kid = svc.get_key(user_id=user.id).key_id
    resp, row = await svc.login(
        key_id=kid,
        device_id=DEV,
        nonce=nonce,
        signature_b64=key.sign(build_message_v2(nonce=nonce, key_id=str(kid), device_id=DEV)),
        auth_service=auth,
        token_store=store,
    )
    assert resp.next_action == "email_verification_required" and row is None
    assert [k async for k in fake_redis.scan_iter(match="bio_pay_block:*")] == [
        f"bio_pay_block:{user.id}"
    ]
    # A bsid-less session is blocked until any PIN check; a bsid session is
    # governed by its own marker only (the unbound key does not apply to it).
    with pytest.raises(PinRequired):
        await _pay(svc, key, user, None)
    with pytest.raises(PinRequired):
        await _pay(svc, key, user, "e" * 32)
    await fake_redis.set(bio_pay_ok_key(user.id, "e" * 32), "1", ex=3600)
    assert await _pay(svc, key, user, "e" * 32)
    await PinService(db=db_session, redis=fake_redis).verify_async(user_id=user.id, pin=PIN)
    assert await _pay(svc, key, user, None)


@pytest.mark.asyncio
async def test_legacy_per_user_key_blocks_bsidless_session(svc, auth, store, user, fake_redis):
    key, _ = await _bio_login(svc, auth, store, user)
    await fake_redis.set(f"bio_pay_block:{user.id}", "1", ex=3600)
    with pytest.raises(PinRequired):
        await _pay(svc, key, user, None)


def test_create_tokens_without_bsid_unchanged():
    assert "bsid" not in decode_token(create_access_token(subject="u"))
    assert "bsid" not in decode_token(create_refresh_token(subject="u", jti="j"))


async def _drop_legacy_block_keys(fake_redis):
    # Simulates TTL expiry, eviction or a flush of any presence-based block key.
    async for k in fake_redis.scan_iter(match="bio_pay_block:*"):
        await fake_redis.delete(k)


async def _bio_login_again(svc, auth, store, user, key):
    row = svc.get_key(user_id=user.id)
    nonce = await svc.create_login_challenge(key_id=row.key_id, device_id=DEV)
    resp, _ = await svc.login(
        key_id=row.key_id,
        device_id=DEV,
        nonce=nonce,
        signature_b64=key.sign(
            build_message_v2(nonce=nonce, key_id=str(row.key_id), device_id=DEV)
        ),
        auth_service=auth,
        token_store=store,
    )
    return key, resp.tokens


@pytest.mark.asyncio
async def test_bsid_session_with_no_redis_keys_is_blocked(svc, auth, store, user, fake_redis):
    key, tokens = await _bio_login(svc, auth, store, user)
    bsid = decode_token(tokens.access_token)["bsid"]
    await _drop_legacy_block_keys(fake_redis)
    with pytest.raises(PinRequired):
        await _pay(svc, key, user, bsid)


@pytest.mark.asyncio
async def test_pin_verify_in_session_unblocks_payment(svc, auth, store, pin, user, fake_redis):
    key, tokens = await _bio_login(svc, auth, store, user)
    bsid = decode_token(tokens.access_token)["bsid"]
    await _drop_legacy_block_keys(fake_redis)
    await pin.verify_async(user_id=user.id, pin=PIN, bsid=bsid)
    assert await _pay(svc, key, user, bsid)


@pytest.mark.asyncio
async def test_ok_marker_ttl_is_refresh_lifetime(svc, auth, store, pin, user, fake_redis):
    _, tokens = await _bio_login(svc, auth, store, user)
    bsid = decode_token(tokens.access_token)["bsid"]
    await pin.verify_async(user_id=user.id, pin=PIN, bsid=bsid)
    ttl = await fake_redis.ttl(bio_pay_ok_key(user.id, bsid))
    assert REFRESH_TOKEN_TTL_DAYS * 86400 - 60 < ttl <= REFRESH_TOKEN_TTL_DAYS * 86400


@pytest.mark.asyncio
async def test_rotated_pair_keeps_bsid_and_stays_blocked_until_pin(
    svc, auth, store, pin, user, fake_redis
):
    key, tokens = await _bio_login(svc, auth, store, user)
    bsid = decode_token(tokens.access_token)["bsid"]
    await _drop_legacy_block_keys(fake_redis)  # the old block key is gone by rotation time
    rotated = await auth.refresh(tokens.refresh_token)
    rbsid = decode_token(rotated.access_token)["bsid"]
    assert rbsid == bsid
    with pytest.raises(PinRequired):
        await _pay(svc, key, user, rbsid)
    await pin.verify_async(user_id=user.id, pin=PIN, bsid=rbsid)
    assert await _pay(svc, key, user, rbsid)


@pytest.mark.asyncio
async def test_marker_of_one_session_does_not_unblock_another(
    svc, auth, store, pin, user, fake_redis
):
    key, a = await _bio_login(svc, auth, store, user)
    _, b = await _bio_login_again(svc, auth, store, user, key)
    bsid_a = decode_token(a.access_token)["bsid"]
    bsid_b = decode_token(b.access_token)["bsid"]
    assert bsid_a != bsid_b
    await pin.verify_async(user_id=user.id, pin=PIN, bsid=bsid_a)
    assert await _pay(svc, key, user, bsid_a)
    with pytest.raises(PinRequired):
        await _pay(svc, key, user, bsid_b)
