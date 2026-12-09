"""ANCHOR_OWN_BANK_CODE: required outside dev/test, six digits, never defaulted in code."""

import pytest

from app.core.config import Settings
from tests.core.test_config_item_keys import _BASE as _ITEM_BASE
from tests.core.test_config_item_keys import _key


def _make(**overrides):
    base = {**_ITEM_BASE, "ITEM_ENCRYPTION_KEYS": f"k1:{_key()}", "ITEM_ACTIVE_KEY_ID": "k1"}
    return Settings(**{**base, **overrides})


@pytest.mark.parametrize("env", ["staging", "production", "prod"])
def test_required_outside_dev(env):
    with pytest.raises(ValueError, match="ANCHOR_OWN_BANK_CODE"):
        _make(ENVIRONMENT=env, ANCHOR_OWN_BANK_CODE=None)
    with pytest.raises(ValueError, match="ANCHOR_OWN_BANK_CODE"):
        _make(ENVIRONMENT=env, ANCHOR_OWN_BANK_CODE="  ")


@pytest.mark.parametrize("bad", ["23", "0000231", "00002A", "000 023", "\u0660" * 6])
def test_must_be_six_digits_wherever_set(bad):
    with pytest.raises(ValueError, match="ANCHOR_OWN_BANK_CODE"):
        _make(ENVIRONMENT="staging", ANCHOR_OWN_BANK_CODE=bad)
    with pytest.raises(ValueError, match="ANCHOR_OWN_BANK_CODE"):
        _make(ENVIRONMENT="development", ANCHOR_OWN_BANK_CODE=bad)


def test_valid_code_loads_and_dev_may_leave_it_unset():
    assert (
        _make(ENVIRONMENT="production", ANCHOR_OWN_BANK_CODE="999999").ANCHOR_OWN_BANK_CODE
        == "999999"
    )
    assert _make(ENVIRONMENT="development", ANCHOR_OWN_BANK_CODE=None).ANCHOR_OWN_BANK_CODE is None


def test_no_code_default():
    assert Settings.model_fields["ANCHOR_OWN_BANK_CODE"].default is None


def test_required_in_dev_when_the_real_anchor_client_would_run():
    with pytest.raises(ValueError, match="ANCHOR_OWN_BANK_CODE"):
        _make(ENVIRONMENT="development", ANCHOR_API_KEY="set-at-runtime", ANCHOR_OWN_BANK_CODE=None)
    # the fake client (forced, or no key) keeps the dev fallback
    assert (
        _make(
            ENVIRONMENT="development", ANCHOR_API_KEY=None, ANCHOR_OWN_BANK_CODE=None
        ).ANCHOR_OWN_BANK_CODE
        is None
    )
    forced = _make(
        ENVIRONMENT="development",
        ANCHOR_API_KEY="set-at-runtime",
        FORCE_FAKE_PROVIDERS=True,
        ANCHOR_OWN_BANK_CODE=None,
    )
    assert forced.ANCHOR_OWN_BANK_CODE is None
