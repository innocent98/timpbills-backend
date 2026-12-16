"""Every credential/session reset must delete the user's biometric key (spec 3.6)."""
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_db, get_redis, get_token_store
from app.core.limiter import limiter
from app.core.security import (
    create_access_token,
    create_pin_setup_token,
    create_refresh_token,
    hash_password,
    hash_pin,
)
from app.db.models.biometric_key import BiometricKey
from app.db.models.otp import OtpCode, OtpPurpose
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.email.fake import FakeEmailClient
from app.integrations.termii.fake import FakeTermiiClient
from app.main import app
from app.services.account_deletion_service import AccountDeletionService
from app.services.admin_service import AdminService
from app.services.auth_service import AuthService
from app.services.pin_service import InvalidPinLoginToken, PinService
from app.services.token_revocation_service import TokenRevocationService
from app.services.token_store import RedisTokenStore

PW = "Secret1!"


def _user(db, *, pin="1357", email_verified=True, phone_verified=True) -> User:
    s = uuid.uuid4().hex[:8]
    u = User(
        email=f"rev_{s}@test.co", phone=f"+234811{s[:7]}", full_name="Rev User",
        password_hash=hash_password(PW),
        pin_hash=hash_pin(pin) if pin else None,
        referral_code=f"R{s[:7].upper()}", is_active=True,
        email_verified=email_verified, is_phone_verified=phone_verified,
    )
    db.add(u)
    db.commit()
    db.add(BiometricKey(
        user_id=u.id, device_id="dev_aaaaaaaaaaaaaaaa", public_key="pk", platform="ios",
    ))
    db.commit()
    return u


def _has_key(db, user_id) -> bool:
    db.expire_all()
    return db.query(BiometricKey).filter_by(user_id=user_id).count() > 0


@pytest_asyncio.fixture
async def fake_redis():
    r = FakeRedis(decode_responses=True)
    yield r
    await r.aclose()


@pytest.fixture
def store(fake_redis):
    return RedisTokenStore(redis=fake_redis)


def _auth(db, store, redis=None):
    return AuthService(
        db=db, sms=FakeTermiiClient(), email=FakeEmailClient(),
        token_store=store, redis=redis,
    )


@pytest.mark.asyncio
async def test_set_pin_deletes_key(db_session, store):
    u = _user(db_session, pin=None)
    await _auth(db_session, store).set_pin(u.id, "2468")
    assert not _has_key(db_session, u.id)


@pytest.mark.asyncio
async def test_set_pin_first_time_deletes_key(db_session, store, fake_redis):
    u = _user(db_session, pin=None)
    tok = create_pin_setup_token(user_id=str(u.id))
    await _auth(db_session, store).set_pin_first_time(
        scoped_token=tok, pin="2468",
        revocation_svc=TokenRevocationService(redis=fake_redis),
    )
    assert not _has_key(db_session, u.id)


@pytest.mark.asyncio
async def test_change_pin_deletes_key(db_session, store, fake_redis):
    from app.core.security import create_refresh_token

    u = _user(db_session)
    jti = uuid.uuid4().hex
    refresh = create_refresh_token(subject=str(u.id), jti=jti)
    await store.save(user_id=str(u.id), jti=jti, ttl_seconds=3600)
    await PinService(db=db_session, redis=fake_redis).change_pin(
        user=u, refresh_token=refresh, old_pin="1357", new_pin="2468",
        token_store=store,
    )
    assert not _has_key(db_session, u.id)


@pytest.mark.asyncio
async def test_change_pin_legacy_path_deletes_key(db_session, store, fake_redis):
    u = _user(db_session)
    await PinService(db=db_session, redis=fake_redis).change_pin(
        user=u, refresh_token=None, old_pin="1357", new_pin="2468",
        token_store=store,
    )
    assert not _has_key(db_session, u.id)


@pytest.mark.asyncio
async def test_confirm_phone_change_deletes_key(db_session, store, fake_redis):
    u = _user(db_session)
    svc = _auth(db_session, store, fake_redis)
    await fake_redis.set(
        svc._phone_change_key("req1"), f"{u.id}|+2348099000111|123456"
    )
    await svc.confirm_phone_change(u.id, "req1", "123456")
    assert not _has_key(db_session, u.id)


@pytest.mark.asyncio
async def test_reset_password_deletes_key(db_session, store):
    u = _user(db_session)
    db_session.add(OtpCode(
        user_id=u.id, phone=u.phone, code_hash=hash_pin("654321"),
        purpose=OtpPurpose.password_reset,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    ))
    db_session.commit()
    await _auth(db_session, store).reset_password(u.email, "654321", "NewSecret1!")
    assert not _has_key(db_session, u.id)


@pytest.mark.asyncio
async def test_refresh_replay_deletes_key(db_session, store):
    u = _user(db_session)
    token = create_refresh_token(subject=str(u.id), jti=uuid.uuid4().hex)
    # jti never saved in the store and no grace entry: replay branch.
    with pytest.raises(ValueError, match="INVALID_TOKEN"):
        await _auth(db_session, store).refresh(token)
    assert not _has_key(db_session, u.id)


@pytest.mark.asyncio
async def test_pin_login_replay_deletes_key(db_session, store, fake_redis):
    u = _user(db_session)
    token = create_refresh_token(subject=str(u.id), jti=uuid.uuid4().hex)
    with pytest.raises(InvalidPinLoginToken):
        await PinService(db=db_session, redis=fake_redis).verify_refresh_for_login(
            refresh_token=token, token_store=store,
        )
    assert not _has_key(db_session, u.id)


@pytest.mark.asyncio
async def test_admin_phone_change_deletes_key(db_session, store):
    u = _user(db_session)
    await AdminService(db=db_session).update_user(
        user_id=str(u.id), patch={"phone": "+2348099000222"},
        actor=type("A", (), {"id": uuid.uuid4(), "email": "a@x.co"})(),
        token_store=store,
    )
    assert not _has_key(db_session, u.id)


@pytest.mark.asyncio
async def test_account_deletion_request_deletes_key(db_session, store):
    u = _user(db_session)
    db_session.add(Wallet(
        id=uuid.uuid4(), user_id=u.id, balance=Decimal("0.00"),
        balance_cap=Decimal("50000.00"),
    ))
    db_session.commit()
    with patch("app.services.account_deletion_service.dispatch_delay"):
        await AccountDeletionService(db=db_session, token_store=store).request_deletion(user=u)
    assert not _has_key(db_session, u.id)


def test_anonymisation_task_deletes_key(db_session):
    u = _user(db_session)
    u.is_active = False
    u.deleted_at = datetime.now(UTC) - timedelta(days=31)
    db_session.add(Wallet(
        id=uuid.uuid4(), user_id=u.id, balance=Decimal("0.00"),
        balance_cap=Decimal("50000.00"),
    ))
    db_session.commit()
    from app.workers.tasks import account_tasks as at

    orig = db_session.close
    db_session.close = lambda: None
    try:
        with patch.object(at, "SessionLocal", lambda: db_session):
            at.anonymize_deleted_accounts()
    finally:
        db_session.close = orig
    assert not _has_key(db_session, u.id)


@pytest_asyncio.fixture
async def client(db_session, fake_redis):
    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = lambda: RedisTokenStore(redis=fake_redis)
    app.dependency_overrides[get_redis] = lambda: fake_redis
    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    limiter.enabled = True
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_password_change_endpoint_deletes_key(client, db_session):
    u = _user(db_session)
    headers = {"Authorization": f"Bearer {create_access_token(subject=str(u.id))}"}
    r = await client.post(
        "/api/v1/auth/password/change", headers=headers,
        json={"old_password": PW, "new_password": "Newpass2!"},
    )
    assert r.status_code == 204, r.text
    assert not _has_key(db_session, u.id)


@pytest.mark.asyncio
async def test_logout_endpoint_deletes_key(client, db_session):
    u = _user(db_session)
    headers = {"Authorization": f"Bearer {create_access_token(subject=str(u.id))}"}
    r = await client.post("/api/v1/auth/logout", headers=headers)
    assert r.status_code == 204, r.text
    assert not _has_key(db_session, u.id)


@pytest.mark.asyncio
async def test_logout_keeps_key_when_login_flag_on(client, db_session, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "AUTH_BIOMETRIC_ENABLED", True)
    monkeypatch.setattr(settings, "AUTH_BIOMETRIC_LOGIN_ENABLED", True)
    u = _user(db_session)
    headers = {"Authorization": f"Bearer {create_access_token(subject=str(u.id))}"}
    r = await client.post("/api/v1/auth/logout", headers=headers)
    assert r.status_code == 204, r.text
    assert _has_key(db_session, u.id)


@pytest.mark.asyncio
async def test_logout_deletes_key_when_login_flag_off(client, db_session, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "AUTH_BIOMETRIC_ENABLED", True)
    monkeypatch.setattr(settings, "AUTH_BIOMETRIC_LOGIN_ENABLED", False)
    u = _user(db_session)
    headers = {"Authorization": f"Bearer {create_access_token(subject=str(u.id))}"}
    r = await client.post("/api/v1/auth/logout", headers=headers)
    assert r.status_code == 204, r.text
    assert not _has_key(db_session, u.id)


@pytest.mark.asyncio
async def test_admin_email_change_deletes_key(db_session, store):
    u = _user(db_session)
    await AdminService(db=db_session).update_user(
        user_id=str(u.id), patch={"email": f"new_{uuid.uuid4().hex[:8]}@test.co"},
        actor=type("A", (), {"id": uuid.uuid4(), "email": "a@x.co"})(),
        token_store=store,
    )
    assert not _has_key(db_session, u.id)


@pytest.mark.asyncio
async def test_admin_same_email_keeps_key(db_session, store):
    u = _user(db_session)
    await AdminService(db=db_session).update_user(
        user_id=str(u.id), patch={"email": u.email},
        actor=type("A", (), {"id": uuid.uuid4(), "email": "a@x.co"})(),
        token_store=store,
    )
    assert _has_key(db_session, u.id)


@pytest.mark.asyncio
async def test_set_pin_first_time_refuses_suspended_user_before_writing(
    db_session, store, fake_redis,
):
    """AML Task 5a: a held user cannot set a PIN or lose their key via setup."""
    from app.db.models._enums import UserAccessState
    from app.services.user_access_errors import AccountSuspended

    u = _user(db_session, pin=None)
    u.access_state = UserAccessState.suspended
    db_session.commit()
    tok = create_pin_setup_token(user_id=str(u.id))
    with pytest.raises(AccountSuspended):
        await _auth(db_session, store).set_pin_first_time(
            scoped_token=tok, pin="2468",
            revocation_svc=TokenRevocationService(redis=fake_redis),
        )
    db_session.refresh(u)
    assert u.pin_hash is None
    assert _has_key(db_session, u.id)
