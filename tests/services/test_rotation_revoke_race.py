"""A revoke that lands between a refresh token's validation and the save of its
successor must not leave a live pair behind (refresh, pin-login, unlock)."""
# ruff: noqa: F811
# (fixtures come from the sibling module)

from datetime import UTC, datetime

import pytest

import app.services.auth_service as auth_mod
import app.services.pin_service as pin_mod
from app.core.security import decode_token
from app.db.models.user import User
from app.services.biometric_crypto import build_message
from app.services.pin_service import InvalidPinLoginToken
from tests.services.test_biometric_pin_block_session import (  # noqa: F401
    DEV,
    PIN,
    _bio_login,
    auth,
    fake_redis,
    pin,
    store,
    svc,
    user,
)


def _revoke_in_between(monkeypatch, module, db_session, user_id, store):
    """Wrap module.commit_rotation so the stamp commits right before the save,
    exactly as a concurrent password change would (stamp first, revoke_all next)."""
    real = module.commit_rotation
    seen: dict = {}

    async def racing(token_store, **kw):
        u = db_session.query(User).filter_by(id=user_id).one()
        u.tokens_revoked_at = datetime.now(UTC)
        db_session.commit()
        await token_store.revoke_all(user_id=str(user_id))  # revoke_all runs before the save
        seen["new_jti"] = kw["new_jti"]
        return await real(token_store, **kw)

    monkeypatch.setattr(module, "commit_rotation", racing)
    return seen


@pytest.mark.asyncio
async def test_refresh_rotation_racing_a_revoke_leaves_no_live_pair(
    svc, auth, store, user, db_session, monkeypatch
):
    _, tokens = await _bio_login(svc, auth, store, user)
    seen = _revoke_in_between(monkeypatch, auth_mod, db_session, user.id, store)
    with pytest.raises(ValueError, match="INVALID_TOKEN"):
        await auth.refresh(tokens.refresh_token)
    assert not await store.is_valid(user_id=str(user.id), jti=seen["new_jti"])


@pytest.mark.asyncio
async def test_pin_login_rotation_racing_a_revoke_leaves_no_live_pair(
    svc, auth, store, pin, user, db_session, monkeypatch
):
    _, tokens = await _bio_login(svc, auth, store, user)
    seen = _revoke_in_between(monkeypatch, pin_mod, db_session, user.id, store)
    with pytest.raises(InvalidPinLoginToken):
        await pin.pin_login(refresh_token=tokens.refresh_token, pin=PIN, token_store=store)
    assert not await store.is_valid(user_id=str(user.id), jti=seen["new_jti"])


@pytest.mark.asyncio
async def test_unlock_rotation_racing_a_revoke_leaves_no_live_pair(
    svc, auth, store, user, db_session, monkeypatch
):
    key, tokens = await _bio_login(svc, auth, store, user)
    nonce = await svc.create_challenge(user_id=user.id, device_id=DEV, purpose="unlock")
    sig = key.sign(
        build_message(purpose="unlock", nonce=nonce, user_id=str(user.id), device_id=DEV)
    )
    seen = _revoke_in_between(monkeypatch, pin_mod, db_session, user.id, store)
    with pytest.raises(InvalidPinLoginToken):
        await svc.unlock(
            refresh_token=tokens.refresh_token,
            device_id=DEV,
            nonce=nonce,
            signature_b64=sig,
            token_store=store,
        )
    assert not await store.is_valid(user_id=str(user.id), jti=seen["new_jti"])


@pytest.mark.asyncio
async def test_rotation_without_a_revoke_still_succeeds(svc, auth, store, user):
    _, tokens = await _bio_login(svc, auth, store, user)
    rotated = await auth.refresh(tokens.refresh_token)
    assert decode_token(rotated.refresh_token)["jti"]
