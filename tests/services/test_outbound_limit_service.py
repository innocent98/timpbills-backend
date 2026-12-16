"""Shared outbound limits (N1, N2, L9)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.services.anchor_money_errors import LimitExceeded
from app.services.outbound_limit_service import COUNTED_TYPES, OutboundLimitService

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)  # 13:00 in Lagos


def _user(db, tier):
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Obi",
        password_hash="x",
        kyc_level=tier,
    )
    db.add(u)
    db.commit()
    return u


def _tx(db, user, amount, status=TransactionStatus.success, type_=TransactionType.p2p_sent, at=NOW):
    t = Transaction(
        user_id=user.id,
        reference=f"R{uuid4().hex[:20]}",
        type=type_,
        status=status,
        amount=Decimal(amount),
        meta={},
        created_at=at,
    )
    db.add(t)
    db.commit()
    return t


def _svc(db, now=NOW):
    return OutboundLimitService(db, now=lambda: now)


def test_counted_types_are_p2p_bank_transfer_betting_and_card_funding():
    # Card funding counts toward the daily outbound limit (virtual cards decision C8).
    assert COUNTED_TYPES == (
        TransactionType.p2p_sent,
        TransactionType.bank_transfer,
        TransactionType.betting_funding,
        TransactionType.card_funding,
    )


def test_betting_funding_shares_the_daily_total(db_session):
    u = _user(db_session, KycLevel.tier_2)
    _tx(db_session, u, "150000.00", type_=TransactionType.p2p_sent)
    s = _svc(db_session)
    _tx(db_session, u, "30000.00", type_=TransactionType.betting_funding)
    assert s.spent_today(u.id) == Decimal("180000.00")
    with pytest.raises(LimitExceeded):
        s.check(u, Decimal("50000.00"))


def test_bank_transfer_shares_the_daily_total_with_p2p(db_session):
    u = _user(db_session, KycLevel.tier_2)
    _tx(db_session, u, "150000.00", type_=TransactionType.p2p_sent)
    s = _svc(db_session)
    assert s.spent_today(u.id) == Decimal("150000.00")
    s.check(u, Decimal("50000.00"))
    _tx(db_session, u, "50000.00", type_=TransactionType.bank_transfer)
    assert s.spent_today(u.id) == Decimal("200000.00")
    with pytest.raises(LimitExceeded) as e:
        s.check(u, Decimal("50.00"))
    assert e.value.kind == "daily"


def test_fee_and_levy_rows_never_count(db_session):
    u = _user(db_session, KycLevel.tier_2)
    _tx(db_session, u, "10.00", type_=TransactionType.transfer_fee)
    _tx(db_session, u, "50.00", type_=TransactionType.levy)
    assert _svc(db_session).spent_today(u.id) == Decimal("0")


@pytest.mark.parametrize(
    ("tier", "limit"),
    [(KycLevel.tier_0, "50000.00"), (KycLevel.tier_1, "50000.00"), (KycLevel.tier_2, "100000.00")],
)
def test_per_transaction_limit_low_tiers(db_session, tier, limit):
    u = _user(db_session, tier)
    s = _svc(db_session)
    s.check(u, Decimal(limit))
    with pytest.raises(LimitExceeded) as e:
        s.check(u, Decimal(limit) + Decimal("0.01"))
    assert e.value.kind == "per_transaction"
    assert e.value.limit == Decimal(limit)


def test_per_transaction_limit_tier_3(db_session):
    u = _user(db_session, KycLevel.tier_3)
    s = _svc(db_session)
    s.check(u, Decimal("5000000.00"))
    with pytest.raises(LimitExceeded) as e:
        s.check(u, Decimal("5000000.01"))
    assert e.value.kind == "per_transaction"


def test_daily_limit_counts_pending_processing_and_success_not_failed(db_session):
    u = _user(db_session, KycLevel.tier_2)
    _tx(db_session, u, "100000.00", TransactionStatus.pending)
    _tx(db_session, u, "50000.00", TransactionStatus.success)
    _tx(db_session, u, "40000.00", TransactionStatus.processing)
    _tx(db_session, u, "100000.00", TransactionStatus.failed)  # does not count
    s = _svc(db_session)
    assert s.spent_today(u.id) == Decimal("190000.00")
    s.check(u, Decimal("10000.00"))
    with pytest.raises(LimitExceeded) as e:
        s.check(u, Decimal("10000.01"))
    assert e.value.kind == "daily"
    assert e.value.remaining == Decimal("10000.00")
    assert e.value.limit == Decimal("200000.00")


def test_daily_remaining_is_zero_when_used_up(db_session):
    u = _user(db_session, KycLevel.tier_2)
    _tx(db_session, u, "100000.00")
    _tx(db_session, u, "100000.00")
    with pytest.raises(LimitExceeded) as e:
        _svc(db_session).check(u, Decimal("50.00"))
    assert e.value.remaining == Decimal("0.00")


def test_other_types_and_other_users_do_not_count(db_session):
    u = _user(db_session, KycLevel.tier_2)
    other = _user(db_session, KycLevel.tier_2)
    _tx(db_session, u, "150000.00", type_=TransactionType.airtime)
    _tx(db_session, u, "150000.00", type_=TransactionType.p2p_received)
    _tx(db_session, other, "150000.00")
    assert _svc(db_session).spent_today(u.id) == Decimal("0")


def test_daily_total_resets_at_lagos_midnight(db_session):
    u = _user(db_session, KycLevel.tier_2)
    # 22:30 UTC on the 8th is 23:30 Lagos on the 8th
    before = datetime(2026, 12, 8, 22, 30, tzinfo=UTC)
    _tx(db_session, u, "200000.00", at=before)
    assert _svc(db_session, now=before + timedelta(minutes=10)).spent_today(u.id) == Decimal(
        "200000.00"
    )
    # 23:10 UTC is 00:10 Lagos on the 9th: a new day
    after = _svc(db_session, now=before + timedelta(minutes=40))
    assert after.spent_today(u.id) == Decimal("0")
    after.check(u, Decimal("100000.00"))
    # 22:59 UTC is the last minute of the Lagos day
    last = _svc(db_session, now=datetime(2026, 12, 8, 22, 59, tzinfo=UTC))
    with pytest.raises(LimitExceeded):
        last.check(u, Decimal("50.00"))
