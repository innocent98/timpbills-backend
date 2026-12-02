"""A token minted right after a revocation stamp is accepted; one minted before is not.

Revocation stamps and tokens share a clock second in these tests (nothing sleeps).
Tokens carry ``iat_ms`` and the gates compare at millisecond precision, so a login
that happens after the stamp is valid while every earlier token stays revoked.
"""
# ruff: noqa: F811
# (client fixtures come from the sibling test modules)

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

import app.api.deps as deps_mod
import app.services.auth_service as auth_mod
import app.services.pin_service as pin_mod
from app.core.config import settings
from app.core.security import create_access_token
from app.core.security import decode_token
from app.db.models.user import User
from tests.api.test_credential_change_revocation import (  # noqa: F401
    _bearer,
    _change,
    _login,
    _me,
    _refresh,
    _seed,
    client,
)


def _stamp_ms(db_session, user_id) -> int:
    db_session.expire_all()
    u = db_session.query(User).filter_by(id=UUID(str(user_id))).one()
    stamp = u.tokens_revoked_at
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return int(stamp.timestamp() * 1000)


def _uid(tokens) -> str:
    return decode_token(tokens["access_token"])["sub"]


@pytest.mark.asyncio
async def test_password_change_login_right_after_is_accepted(client, db_session):
    phone = "+2348077710001"
    old = await _seed(client, email="subsec1@test.co", phone=phone)
    r = await client.post(
        "/api/v1/auth/password/change",
        headers=_bearer(old),
        json={"old_password": "Secret1!", "new_password": "Newpass2!"},
    )
    assert r.status_code == 204, r.text
    fresh = await _login(client, phone, "Newpass2!")
    assert decode_token(fresh["access_token"])["iat_ms"] > _stamp_ms(db_session, _uid(old))
    assert await _me(client, fresh) == 200
    assert (await _refresh(client, fresh)).status_code == 200
    assert await _me(client, old) == 401
    assert (await _refresh(client, old)).status_code == 401


@pytest.mark.asyncio
async def test_password_reset_login_right_after_is_accepted(client, db_session):
    from app.integrations.termii import factory as termii_factory

    phone = "+2348077710002"
    old = await _seed(client, email="subsec2@test.co", phone=phone)
    sms = termii_factory.get_fake_singleton()
    sms.sent.clear()
    await client.post("/api/v1/auth/password/forgot", json={"identifier": phone})
    code = sms.sent[-1].code_or_message
    r = await client.post(
        "/api/v1/auth/password/reset",
        json={"identifier": phone, "code": code, "new_password": "Newpass2!"},
    )
    assert r.status_code == 200, r.text
    fresh = await _login(client, phone, "Newpass2!")
    assert decode_token(fresh["access_token"])["iat_ms"] > _stamp_ms(db_session, _uid(old))
    assert await _me(client, fresh) == 200
    assert (await _refresh(client, fresh)).status_code == 200
    assert await _me(client, old) == 401


@pytest.mark.asyncio
async def test_pin_change_new_pair_accepted_and_old_rejected(client, db_session):
    phone = "+2348077710003"
    caller = await _seed(client, email="subsec3@test.co", phone=phone)
    other = await _login(client, phone)
    r = await _change(client, caller)
    assert r.status_code == 200, r.text
    new = r.json()["data"]["tokens"]
    # A fresh sign in straight after the change is also valid (its iat is after the stamp).
    later = await _login(client, phone)
    assert await _me(client, new) == 200
    assert await _me(client, later) == 200
    assert await _me(client, caller) == 401
    assert await _me(client, other) == 401


@pytest.mark.asyncio
async def test_admin_phone_change_login_right_after_is_accepted(db_session, admin_ctx, login_admin):
    from tests.api.test_admin_update_user import _seed_user

    c, db, _redis = admin_ctx
    csrf = await login_admin()
    user = _seed_user(db, email="subsec4@e.co", phone="+2348030011111")
    old = {"access_token": create_access_token(subject=str(user.id))}
    r = await c.patch(
        f"/api/v1/admin/users/{user.id}",
        headers={"X-CSRF-Token": csrf},
        json={"phone": "08031234599"},
    )
    assert r.status_code == 200, r.text
    # admin_ctx has no token store, so mint the post-revoke token directly: its iat
    # lands in the stamp's second, after the stamp.
    fresh = {"access_token": create_access_token(subject=str(user.id))}
    assert decode_token(fresh["access_token"])["iat_ms"] > _stamp_ms(db, user.id)
    assert (await c.get("/api/v1/auth/me", headers=_bearer(fresh))).status_code == 200
    assert (await c.get("/api/v1/auth/me", headers=_bearer(old))).status_code == 401


# ---- biometric not-me ---------------------------------------------------------

from tests.api.test_biometric_not_me import NOT_ME, _signed_in  # noqa: E402
from tests.api.test_biometric_login_endpoints import (  # noqa: E402,F401
    _password_session,
    client as bio_client,
    make_client,
)


@pytest.mark.asyncio
async def test_not_me_password_login_right_after_is_accepted(bio_client, db_session, monkeypatch):
    from app.core.security import create_bio_not_me_token

    user, bio_tokens = await _signed_in(bio_client, db_session, monkeypatch)
    r = await bio_client.post(NOT_ME, json={"token": create_bio_not_me_token(user_id=str(user.id))})
    assert r.status_code == 200, r.text
    fresh = await _password_session(bio_client, user)
    assert decode_token(fresh["access_token"])["iat_ms"] > _stamp_ms(db_session, user.id)
    assert (await bio_client.get("/api/v1/auth/me", headers=_bearer(fresh))).status_code == 200
    assert (await bio_client.get("/api/v1/auth/me", headers=_bearer(bio_tokens))).status_code == 401


# ---- account deletion (the user is deactivated, so no login follows) -----------


@pytest.mark.asyncio
async def test_account_deletion_stamp_is_subsecond_safe(db_session, monkeypatch):
    import app.services.account_deletion_service as mod
    from app.core.security import hash_password, token_issued_at_or_before
    from app.services.account_deletion_service import AccountDeletionService

    monkeypatch.setattr(mod, "dispatch_delay", lambda **kw: None)

    class _Store:
        async def revoke_all(self, *, user_id: str) -> None:
            return None

    u = User(
        email="subsec5@test.co",
        phone="+2348077710005",
        full_name="Del User",
        password_hash=hash_password("Secret1!"),
        referral_code="SUBSEC5",
        is_active=True,
        email_verified=True,
        is_phone_verified=True,
    )
    db_session.add(u)
    db_session.commit()
    await AccountDeletionService(db=db_session, token_store=_Store()).request_deletion(user=u)
    db_session.refresh(u)
    stamp = u.tokens_revoked_at
    stamp_ms = (
        int(stamp.replace(tzinfo=UTC).timestamp() * 1000)
        if stamp.tzinfo is None
        else int(stamp.timestamp() * 1000)
    )
    sec = stamp_ms // 1000
    assert token_issued_at_or_before({"iat": sec, "iat_ms": stamp_ms}, stamp) is True
    assert token_issued_at_or_before({"iat": sec, "iat_ms": stamp_ms - 1}, stamp) is True
    assert token_issued_at_or_before({"iat": sec, "iat_ms": stamp_ms + 1}, stamp) is False


# ---- every compare site goes through the helper ---------------------------------


async def _old_stamp(db_session, tokens):
    u = db_session.query(User).filter_by(id=UUID(_uid(tokens))).one()
    u.tokens_revoked_at = datetime.now(UTC) - timedelta(days=365)
    db_session.commit()


@pytest.mark.asyncio
async def test_access_gate_uses_helper(client, db_session, monkeypatch):
    t = await _seed(client, email="subsec6@test.co", phone="+2348077710006")
    await _old_stamp(db_session, t)
    assert await _me(client, t) == 200
    monkeypatch.setattr(deps_mod, "token_issued_at_or_before", lambda p, r: True)
    assert await _me(client, t) == 401


@pytest.mark.asyncio
async def test_refresh_uses_helper(client, db_session, monkeypatch):
    t = await _seed(client, email="subsec7@test.co", phone="+2348077710007")
    await _old_stamp(db_session, t)
    monkeypatch.setattr(auth_mod, "token_issued_at_or_before", lambda p, r: True)
    assert (await _refresh(client, t)).status_code == 401


@pytest.mark.asyncio
async def test_pin_login_uses_helper(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_PIN_LOGIN_ENABLED", True)
    t = await _seed(client, email="subsec8@test.co", phone="+2348077710008")
    await _old_stamp(db_session, t)
    monkeypatch.setattr(pin_mod, "token_issued_at_or_before", lambda p, r: True)
    r = await client.post(
        "/api/v1/auth/pin-login", json={"refresh_token": t["refresh_token"], "pin": "1234"}
    )
    assert r.status_code == 401, r.text


@pytest.mark.asyncio
async def test_pin_change_uses_helper(client, db_session, monkeypatch):
    t = await _seed(client, email="subsec9@test.co", phone="+2348077710009")
    await _old_stamp(db_session, t)
    monkeypatch.setattr(pin_mod, "token_issued_at_or_before", lambda p, r: True)
    r = await _change(client, t)
    assert r.status_code == 401, r.text
    assert r.json()["error"]["code"] == "INVALID_TOKEN"
