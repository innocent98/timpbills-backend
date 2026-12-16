"""BettingService pure helpers: account id, masking, fingerprint, age."""

import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.core.config import settings
from app.db.models.user import User
from app.services.betting_service import (
    ALL_PROVIDERS,
    BettingLimitExceeded,
    InvalidBettingAccount,
    account_fingerprint,
    check_age,
    is_known_minor,
    mask_account_id,
    normalise_account_id,
)


def _user(dob):
    return User(
        id=uuid.uuid4(),
        email="a@b.co",
        phone="+2348000000000",
        full_name="A",
        password_hash="x",
        date_of_birth=dob,
    )


def test_fourteen_sogo_operators_no_msport():
    assert len(ALL_PROVIDERS) == 14
    assert "msport" not in ALL_PROVIDERS and "betway" in ALL_PROVIDERS


@pytest.mark.parametrize("raw", ["", "  ", "ab", "12 34", "a;b", "x" * 31, "12-34"])
def test_bad_account_ids(raw):
    with pytest.raises(InvalidBettingAccount):
        normalise_account_id(raw)


def test_account_id_stripped():
    assert normalise_account_id(" 12345678 ") == "12345678"


def test_mask_keeps_last_four():
    assert mask_account_id("12345678") == "****5678"
    assert mask_account_id("123") == "123"


def test_fingerprint_stable_and_scoped(monkeypatch):
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", "k" * 40)
    a = account_fingerprint("bet9ja", "12345678")
    assert a == account_fingerprint("bet9ja", "12345678")
    assert a != account_fingerprint("betway", "12345678")
    assert "12345678" not in a


def test_age_boundary():
    today = date(2026, 12, 9)
    check_age(_user(date(2008, 12, 9)), today=today)  # turns 18 today
    with pytest.raises(BettingLimitExceeded) as e:
        check_age(_user(date(2008, 12, 10)), today=today)
    assert e.value.reason == "underage"


def test_missing_dob_refuses_but_is_not_a_known_minor():
    with pytest.raises(BettingLimitExceeded) as e:
        check_age(_user(None))
    assert e.value.reason == "dob_missing"
    assert is_known_minor(_user(None)) is False
    assert is_known_minor(_user(date(2020, 1, 1))) is True


def test_min_amount_setting_is_decimal():
    assert settings.BETTING_MIN_NGN == Decimal("100")
