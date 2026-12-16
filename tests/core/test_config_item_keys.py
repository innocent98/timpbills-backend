"""Boot-time validation: outside dev/test the delivered-item key ring must be set
and well formed, so a deploy without it never serves a purchase it would have to
store in the clear. Settings is built directly so host env vars cannot leak in."""
import base64
import os

import pytest
from pydantic import ValidationError

from app.core.config import Settings

_BASE = {
    "SECRET_KEY": "test-secret",
    "DATABASE_URL": "sqlite:///:memory:",
    "FORCE_FAKE_PROVIDERS": False,
    "DOJAH_API_KEY": "real-key",
    "ANCHOR_WEBHOOK_ALLOWED_IPS": "203.0.113.7",
    "TERMII_API_KEY": "tm",
    "RESEND_API_KEY": "re",
    "ANCHOR_OWN_BANK_CODE": "999999",  # placeholder, not a real bank
}


def _key() -> str:
    return base64.b64encode(os.urandom(32)).decode()


def _make(**overrides):
    return Settings(**{**_BASE, **overrides})


@pytest.mark.parametrize("env", ["production", "staging", "preview"])
def test_missing_ring_outside_dev_fails_at_load(env):
    with pytest.raises(ValidationError, match="ITEM_ENCRYPTION_KEYS"):
        _make(ENVIRONMENT=env, ITEM_ENCRYPTION_KEYS=None)


def test_blank_ring_counts_as_missing():
    with pytest.raises(ValidationError, match="ITEM_ENCRYPTION_KEYS"):
        _make(ENVIRONMENT="production", ITEM_ENCRYPTION_KEYS="  ")


@pytest.mark.parametrize("env", ["dev", "development", "test", "testing", "local"])
def test_dev_like_envs_need_no_ring(env):
    assert _make(ENVIRONMENT=env, ITEM_ENCRYPTION_KEYS=None).ITEM_ENCRYPTION_KEYS is None


def test_valid_ring_boots():
    s = _make(ENVIRONMENT="production", ITEM_ENCRYPTION_KEYS=f"k1:{_key()}", ITEM_ACTIVE_KEY_ID="k1")
    assert s.ITEM_ACTIVE_KEY_ID == "k1"


@pytest.mark.parametrize(
    "ring", ["garbage", "k1:short", f"k1:{base64.b64encode(b'x' * 16).decode()}", "k1:!!!"]
)
def test_malformed_ring_fails_at_load(ring):
    with pytest.raises(ValidationError, match="ITEM_ENCRYPTION_KEYS"):
        _make(ENVIRONMENT="production", ITEM_ENCRYPTION_KEYS=ring)


def test_active_id_must_be_in_ring():
    with pytest.raises(ValidationError, match="ITEM_ACTIVE_KEY_ID"):
        _make(ENVIRONMENT="production", ITEM_ENCRYPTION_KEYS=f"k1:{_key()}", ITEM_ACTIVE_KEY_ID="k9")


def test_error_never_echoes_key_material():
    k = _key()
    with pytest.raises(ValidationError) as exc:
        _make(ENVIRONMENT="production", ITEM_ENCRYPTION_KEYS=f"k1:{k}", ITEM_ACTIVE_KEY_ID="k9")
    assert k not in str(exc.value)
