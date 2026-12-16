"""anchor_accounts: one row per (bank, account number); rows without a number are free."""

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from tests.services.test_p2p_recipient_service import make_user

NUMBER = "9000000001"  # placeholder account number, not a real account


def _row(db, number, bank_code, status=AnchorAccountStatus.active):
    user = make_user(db, with_account=False)
    db.add(
        AnchorAccount(user_id=user.id, status=status, account_number=number, bank_code=bank_code)
    )
    db.commit()


def test_same_number_at_the_same_bank_is_refused(db_session):
    _row(db_session, NUMBER, "120001")
    with pytest.raises(IntegrityError):
        _row(db_session, NUMBER, "120001")


def test_same_number_at_another_bank_is_allowed(db_session):
    _row(db_session, NUMBER, "120001")
    _row(db_session, NUMBER, "000023")
    assert db_session.query(AnchorAccount).filter_by(account_number=NUMBER).count() == 2


def test_two_rows_without_a_stored_bank_cannot_share_a_number(db_session):
    _row(db_session, NUMBER, None)
    with pytest.raises(IntegrityError):
        _row(db_session, NUMBER, None)


def test_rows_without_a_number_are_not_constrained(db_session):
    for _ in range(3):
        _row(db_session, None, None, status=AnchorAccountStatus.customer_pending)
    _row(db_session, None, "120001", status=AnchorAccountStatus.number_pending)
    _row(db_session, None, "120001", status=AnchorAccountStatus.number_pending)
    assert (
        db_session.query(AnchorAccount).filter(AnchorAccount.account_number.is_(None)).count() == 5
    )
