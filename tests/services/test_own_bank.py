"""own_bank: the configured code, the dev-only fake fallback, and row-stored codes."""

import pytest

from app.core.config import settings
from app.services.own_bank import (
    FAKE_ANCHOR_BANK_CODE,
    OwnBankCodeMissing,
    is_own_bank_account,
    own_bank_code,
)
from tests.services.test_p2p_recipient_service import make_user


def test_setting_wins(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", "999999")
    assert own_bank_code() == "999999"


def test_dev_and_test_fall_back_to_the_fake_clients_code(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", None)
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    assert own_bank_code() == FAKE_ANCHOR_BANK_CODE


@pytest.mark.parametrize("env", ["staging", "production"])
def test_outside_dev_an_unset_code_fails_closed(monkeypatch, env):
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", None)
    monkeypatch.setattr(settings, "ENVIRONMENT", env)
    with pytest.raises(OwnBankCodeMissing):
        own_bank_code()


def test_is_own_bank_account(db_session, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", "000014")
    u = make_user(db_session)
    number = u.anchor_account.account_number
    assert is_own_bank_account(db_session, "000014", "0000000000")  # our bank, any number
    assert not is_own_bank_account(db_session, "000023", number)  # row has no stored code
    u.anchor_account.bank_code = "000023"
    db_session.commit()
    assert is_own_bank_account(db_session, "000023", number)  # stored code wins
    assert not is_own_bank_account(db_session, "000023", "1111111111")
