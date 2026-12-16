"""Bank transfer fee, free count and stamp duty (phase 6, L6, L7, N1, N2)."""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.app_setting import AppSetting
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.services.bank_transfer_fee_service import BankTransferFeeService

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)  # 13:00 in Lagos


def _user(db):
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Obi",
        password_hash="x",
        kyc_level=KycLevel.tier_2,
    )
    db.add(u)
    db.commit()
    return u


def _tx(db, user, status=TransactionStatus.success, type_=TransactionType.bank_transfer, at=NOW):
    t = Transaction(
        user_id=user.id,
        reference=f"R{uuid4().hex[:20]}",
        type=type_,
        status=status,
        amount=Decimal("100.00"),
        meta={},
        created_at=at,
    )
    db.add(t)
    db.commit()
    return t


def _svc(db, now=NOW):
    return BankTransferFeeService(db, now=lambda: now)


def _set(db, key, value):
    db.add(AppSetting(key=key, value=value))
    db.commit()


def test_first_three_free_fourth_costs_ten(db_session):
    u = _user(db_session)
    s = _svc(db_session)
    for left in (3, 2, 1):
        q = s.quote(u, Decimal("1000.00"))
        assert (q.fee, q.free_left_today) == (Decimal("0.00"), left)
        _tx(db_session, u)
    q = s.quote(u, Decimal("1000.00"))
    assert q.fee == Decimal("10.00") and q.free_left_today == 0
    assert q.total == Decimal("1010.00")


def test_failed_and_refunded_do_not_use_free_slots(db_session):
    u = _user(db_session)
    _tx(db_session, u, status=TransactionStatus.failed)
    _tx(db_session, u, status=TransactionStatus.refunded)
    _tx(db_session, u, status=TransactionStatus.refund_pending)
    assert _svc(db_session).free_left_today(u) == 3
    _tx(db_session, u, status=TransactionStatus.pending)
    _tx(db_session, u, status=TransactionStatus.processing)
    assert _svc(db_session).free_left_today(u) == 1


def test_only_bank_transfer_rows_count(db_session):
    u = _user(db_session)
    _tx(db_session, u, type_=TransactionType.p2p_sent)
    _tx(db_session, u, type_=TransactionType.transfer_fee)
    other = _user(db_session)
    _tx(db_session, other)
    assert _svc(db_session).free_left_today(u) == 3


def test_free_count_resets_at_lagos_midnight(db_session):
    u = _user(db_session)
    # 23:30 Lagos on the 7th is 22:30 UTC; 00:30 Lagos on the 8th is 23:30 UTC the 7th.
    _tx(db_session, u, at=datetime(2026, 12, 7, 22, 30, tzinfo=UTC))
    _tx(db_session, u, at=datetime(2026, 12, 7, 22, 45, tzinfo=UTC))
    _tx(db_session, u, at=datetime(2026, 12, 7, 22, 59, tzinfo=UTC))
    assert _svc(db_session, datetime(2026, 12, 7, 22, 59, 30, tzinfo=UTC)).free_left_today(u) == 0
    # one minute later it is 00:00 Lagos on the 8th: a fresh day
    assert _svc(db_session, datetime(2026, 12, 7, 23, 0, 1, tzinfo=UTC)).free_left_today(u) == 3


def test_fee_settings_override_defaults(db_session):
    u = _user(db_session)
    _set(db_session, "anchor_bank_free_per_day", "1")
    _set(db_session, "anchor_bank_fee_naira", "25")
    s = _svc(db_session)
    assert s.quote(u, Decimal("500.00")).fee == Decimal("0.00")
    _tx(db_session, u)
    q = s.quote(u, Decimal("500.00"))
    assert q.fee == Decimal("25.00") and q.free_left_today == 0


def test_duty_applies_from_10000_exactly(db_session):
    u = _user(db_session)
    s = _svc(db_session)
    assert s.stamp_duty(Decimal("9999.99")) == Decimal("0.00")
    assert s.stamp_duty(Decimal("10000.00")) == Decimal("50.00")
    assert s.quote(u, Decimal("10000.00")).total == Decimal("10050.00")


def test_duty_mode_none_no_levy(db_session):
    u = _user(db_session)
    _set(db_session, "anchor_nip_stamp_duty_mode", "none")
    s = _svc(db_session)
    assert s.stamp_duty(Decimal("50000.00")) == Decimal("0.00")
    assert s.quote(u, Decimal("50000.00")).total == Decimal("50000.00")


def test_quote_preview_shape(db_session):
    u = _user(db_session)
    q = _svc(db_session).quote(u, Decimal("10000.00"))
    assert q.as_preview() == {
        "amount": "10000.00",
        "fee": "0.00",
        "stamp_duty": "50.00",
        "total": "10050.00",
        "free_transfers_left_today": 3,
        "daily_remaining": "200000.00",
    }


@pytest.mark.parametrize("bad", ["abc", "-5"])
def test_bad_fee_setting_fails_closed_to_default(db_session, bad):
    u = _user(db_session)
    _set(db_session, "anchor_bank_fee_naira", bad)
    _tx(db_session, u)
    _tx(db_session, u)
    _tx(db_session, u)
    assert _svc(db_session).quote(u, Decimal("500.00")).fee == Decimal("10.00")
