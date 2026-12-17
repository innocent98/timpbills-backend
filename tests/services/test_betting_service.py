"""BettingService pure helpers: account id, masking, fingerprint, age."""

import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.integrations.sogo.errors import SogoPermanentError
from app.db.models.user import User
from app.services.betting_service import (
    ALL_PROVIDERS,
    BettingLimitExceeded,
    BettingService,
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


@pytest.mark.parametrize("raw", ["7000000001", " 8000000002", "9010000003", "07000000001"])
def test_sportybet_phone_gets_its_leading_zero(raw):
    """SportyBet shows the ID without the 0; Sogo refuses it without one."""
    assert normalise_account_id(raw, "sportybet") == "0" + raw.strip().lstrip("0")


@pytest.mark.parametrize(
    "raw, provider",
    [("7000000001", "bet9ja"), ("1234567890", "sportybet"), ("700000000", "sportybet")],
)
def test_other_ids_are_left_alone(raw, provider):
    assert normalise_account_id(raw, provider) == raw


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


class _RefusingSogo:
    seen: str | None = None

    async def bet_verify_account(self, *, provider, account_id):
        self.seen = account_id
        raise SogoPermanentError("verification_failed", 422)


async def test_refused_check_sends_the_zero_and_logs_why_without_the_id(monkeypatch):
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", "k" * 40)
    sogo = _RefusingSogo()
    service = BettingService.__new__(BettingService)
    service._sogo = sogo
    monkeypatch.setattr(service, "require_provider", lambda slug: _Op(), raising=False)
    monkeypatch.setattr(service, "_read_marker", _no_marker, raising=False)
    monkeypatch.setattr("app.services.betting_service.check_age", lambda u: None)
    monkeypatch.setattr("app.services.betting_service.check_account_age", lambda u: None)

    logged: list[str] = []
    monkeypatch.setattr(
        "app.services.betting_service.log",
        SimpleNamespace(info=lambda msg, *args: logged.append(msg % args)),
    )

    with pytest.raises(InvalidBettingAccount):
        await service.verify_account(_user(date(1990, 1, 1)), "sportybet", "7000000001")

    assert sogo.seen == "07000000001"
    assert logged == [
        "betting verify not found: provider=sportybet code=verification_failed status=422"
    ]


class _Op:
    slug = "sportybet"


async def _no_marker(*args):
    return None
