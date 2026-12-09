"""Boot-time validation: outside dev/test the SMS and email keys are required,
so a deploy without them never serves traffic (the factories already refuse at
call time; this refuses at boot, like the Dojah gate).

Settings is built directly with every relevant field explicit so host / CI env
vars cannot leak in.
"""

import pytest
from pydantic import ValidationError

from app.core.config import FAKE_ELIGIBLE_ENVS, Settings

_BASE = {
    "SECRET_KEY": "test-secret",
    "DATABASE_URL": "sqlite:///:memory:",
    "FORCE_FAKE_PROVIDERS": False,
    "DOJAH_API_KEY": "real-key",
    "ANCHOR_WEBHOOK_ALLOWED_IPS": "203.0.113.7",
    "ITEM_ENCRYPTION_KEYS": "k1:QUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUE=",  # placeholder test key, not a secret
    "ANCHOR_OWN_BANK_CODE": "999999",  # placeholder, not a real bank
}


def _make(**overrides):
    return Settings(**{**_BASE, **overrides})


@pytest.mark.parametrize("env", ["production", "staging", "preview"])
def test_missing_termii_key_outside_dev_fails_at_load(env):
    with pytest.raises(ValidationError, match="TERMII_API_KEY"):
        _make(ENVIRONMENT=env, TERMII_API_KEY=None, RESEND_API_KEY="re_key")


@pytest.mark.parametrize("env", ["production", "staging"])
def test_missing_resend_key_outside_dev_fails_at_load(env):
    with pytest.raises(ValidationError, match="RESEND_API_KEY"):
        _make(ENVIRONMENT=env, TERMII_API_KEY="tm_key", RESEND_API_KEY=None)


def test_blank_keys_count_as_missing():
    with pytest.raises(ValidationError, match="TERMII_API_KEY"):
        _make(ENVIRONMENT="production", TERMII_API_KEY="  ", RESEND_API_KEY="re_key")


def test_both_missing_names_both_keys():
    with pytest.raises(ValidationError) as exc:
        _make(ENVIRONMENT="production", TERMII_API_KEY=None, RESEND_API_KEY=None)
    assert "TERMII_API_KEY" in str(exc.value) and "RESEND_API_KEY" in str(exc.value)


def test_error_never_echoes_a_configured_secret():
    with pytest.raises(ValidationError) as exc:
        _make(ENVIRONMENT="production", TERMII_API_KEY="tm_SECRETVALUE", RESEND_API_KEY=None)
    assert "tm_SECRETVALUE" not in str(exc.value)


def test_production_with_both_keys_loads():
    s = _make(ENVIRONMENT="production", TERMII_API_KEY="tm_key", RESEND_API_KEY="re_key")
    assert s.TERMII_API_KEY == "tm_key"


@pytest.mark.parametrize("env", sorted(FAKE_ELIGIBLE_ENVS))
def test_dev_envs_load_without_keys(env):
    s = _make(ENVIRONMENT=env, FORCE_FAKE_PROVIDERS=True, TERMII_API_KEY=None, RESEND_API_KEY=None)
    assert s.TERMII_API_KEY is None


def test_every_factory_uses_the_shared_fake_eligible_set():
    """One definition: a factory with its own copy can drift from the config."""
    from app.integrations.email import factory as email_f
    from app.integrations.paystack import factory as paystack_f
    from app.integrations.sogo import factory as sogo_f
    from app.integrations.termii import factory as termii_f
    from app.integrations.vtpass import factory as vtpass_f

    for mod in (email_f, paystack_f, sogo_f, termii_f, vtpass_f):
        assert mod.FAKE_ELIGIBLE_ENVS is FAKE_ELIGIBLE_ENVS, mod.__name__
        assert not hasattr(mod, "_FAKE_ELIGIBLE_ENVS"), mod.__name__
