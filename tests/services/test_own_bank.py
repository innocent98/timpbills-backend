"""own_bank: the configured code, the dev-only fake fallback, and the bank-aware row match."""

import pytest

from app.core.config import settings
from app.db.models.anchor_account import AnchorAccountStatus
from app.services.own_bank import (
    FAKE_ANCHOR_BANK_CODE,
    OwnBankCodeMissing,
    find_own_account,
    own_bank_code,
)
from tests.services.test_p2p_recipient_service import make_user

NINEPSB = "120001"
PROVIDUS = "000023"


def test_setting_wins(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", "999999")
    assert own_bank_code() == "999999"


def test_dev_with_the_fake_client_falls_back_to_the_fakes_code(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", None)
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "FORCE_FAKE_PROVIDERS", True)
    assert own_bank_code() == FAKE_ANCHOR_BANK_CODE


def test_dev_with_a_real_anchor_key_has_no_fallback(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", None)
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "FORCE_FAKE_PROVIDERS", False)
    monkeypatch.setattr(settings, "ANCHOR_API_KEY", "set-at-runtime")
    with pytest.raises(OwnBankCodeMissing):
        own_bank_code()


@pytest.mark.parametrize("env", ["staging", "production"])
def test_outside_dev_an_unset_code_fails_closed(monkeypatch, env):
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", None)
    monkeypatch.setattr(settings, "ENVIRONMENT", env)
    with pytest.raises(OwnBankCodeMissing):
        own_bank_code()


def test_find_own_account_is_bank_aware(db_session, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", NINEPSB)
    u = make_user(db_session)
    number = u.anchor_account.account_number
    # no stored code: only the configured bank counts
    assert find_own_account(db_session, NINEPSB, number).user_id == u.id
    assert find_own_account(db_session, PROVIDUS, number) is None
    # a stored code is the account's real bank: it wins, the other bank does not match
    u.anchor_account.bank_code = PROVIDUS
    db_session.commit()
    assert find_own_account(db_session, PROVIDUS, number).user_id == u.id
    assert find_own_account(db_session, NINEPSB, number) is None
    assert find_own_account(db_session, PROVIDUS, "1111111111") is None


def test_find_own_account_ignores_status(db_session, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", NINEPSB)
    u = make_user(db_session, status=AnchorAccountStatus.frozen)
    assert find_own_account(db_session, NINEPSB, u.anchor_account.account_number).user_id == u.id
