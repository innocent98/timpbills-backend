"""DOJAH_SANDBOX_BVN_ALIASES: a staging-only escape hatch for Dojah's sandbox,
which answers its test BVN with a fixed identity carrying a different BVN.

It must never load in production or against a non-sandbox Dojah, and its
values (BVN-shaped digits) must never appear in errors or the settings repr.
All digits here are made up.
"""

import pytest
from pydantic import ValidationError

from app.core.config import Settings

TYPED = "11111111122"
RETURNED = "99999999901"
PAIR = f"{TYPED}:{RETURNED}"

_BASE = {
    "SECRET_KEY": "test-secret",
    "DATABASE_URL": "sqlite:///:memory:",
    "FORCE_FAKE_PROVIDERS": False,
    "DOJAH_API_KEY": "real-key",
}


def _make(**overrides):
    return Settings(**{**_BASE, **overrides})


def _no_digits_in(err: ValidationError) -> None:
    text = str(err)
    assert TYPED not in text and RETURNED not in text


def test_refused_in_production():
    with pytest.raises(ValidationError, match="DOJAH_SANDBOX_BVN_ALIASES") as exc:
        _make(ENVIRONMENT="production", DOJAH_ENVIRONMENT="sandbox", DOJAH_SANDBOX_BVN_ALIASES=PAIR)
    _no_digits_in(exc.value)


@pytest.mark.parametrize("mode", ["production", "live", ""])
def test_refused_when_dojah_not_in_sandbox(mode):
    with pytest.raises(ValidationError, match="DOJAH_SANDBOX_BVN_ALIASES") as exc:
        _make(ENVIRONMENT="staging", DOJAH_ENVIRONMENT=mode, DOJAH_SANDBOX_BVN_ALIASES=PAIR)
    _no_digits_in(exc.value)


@pytest.mark.parametrize(
    "bad",
    [
        TYPED,
        f"{TYPED}:123",
        f"{TYPED}:{RETURNED},oops",
        f"{TYPED}:{TYPED}",
        f"{TYPED}:{RETURNED},{TYPED}:11111111133",
    ],
)
def test_malformed_value_refused_without_echoing_it(bad):
    with pytest.raises(ValidationError, match="DOJAH_SANDBOX_BVN_ALIASES") as exc:
        _make(ENVIRONMENT="staging", DOJAH_ENVIRONMENT="sandbox", DOJAH_SANDBOX_BVN_ALIASES=bad)
    _no_digits_in(exc.value)


def test_loads_on_staging_sandbox_and_is_hidden_from_repr():
    s = _make(
        ENVIRONMENT="staging",
        DOJAH_ENVIRONMENT="sandbox",
        DOJAH_SANDBOX_BVN_ALIASES=f" {PAIR} , 11111111133:99999999902 ",
    )
    assert s.dojah_sandbox_bvn_aliases() == {
        TYPED: RETURNED,
        "11111111133": "99999999902",
    }
    assert TYPED not in repr(s) and RETURNED not in str(s.model_dump())


@pytest.mark.parametrize("env", ["production", "staging"])
def test_unset_is_empty_everywhere(env):
    s = _make(ENVIRONMENT=env, DOJAH_ENVIRONMENT="production")
    assert s.dojah_sandbox_bvn_aliases() == {}
