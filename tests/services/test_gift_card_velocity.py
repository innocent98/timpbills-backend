"""GiftCardService.check_velocity: per-tx, rolling 24 h amount and count,
and the new-account cooling period."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fakeredis.aioredis import FakeRedis

from app.core.config import settings
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.integrations.sogo.fake import FakeSogoClient
from app.services.gift_card_service import GiftCardLimitExceeded, GiftCardService


@pytest.fixture(autouse=True)
def _limits(monkeypatch):
    monkeypatch.setattr(settings, "GIFT_CARD_MAX_PER_TX_NGN", Decimal("200000"))
    monkeypatch.setattr(settings, "GIFT_CARD_DAILY_LIMIT_NGN", Decimal("300000"))
    monkeypatch.setattr(settings, "GIFT_CARD_DAILY_MAX_COUNT", 5)
    monkeypatch.setattr(settings, "GIFT_CARD_MIN_ACCOUNT_AGE_HOURS", 24)


def _svc(db) -> GiftCardService:
    return GiftCardService(db=db, redis=FakeRedis(decode_responses=True), sogo=FakeSogoClient())


def _user(db, *, age_hours: int = 72) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"gc-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="Velocity Test",
        password_hash="x",
        is_active=True,
    )
    user.created_at = datetime.now(UTC) - timedelta(hours=age_hours)
    db.add(user)
    db.commit()
    return user


def _tx(db, user, amount, status=TransactionStatus.success, *, hours_ago: int = 1) -> None:
    tx = Transaction(
        user_id=user.id,
        reference=f"REF{uuid.uuid4().hex[:12]}",
        type=TransactionType.gift_card,
        status=status,
        amount=Decimal(amount),
        fee=Decimal("0.00"),
        meta={},
    )
    tx.created_at = datetime.now(UTC) - timedelta(hours=hours_ago)
    db.add(tx)
    db.commit()


def test_within_limits_passes(db_session):
    _svc(db_session).check_velocity(_user(db_session), Decimal("1000.00"))


def test_per_tx_limit(db_session):
    with pytest.raises(GiftCardLimitExceeded) as e:
        _svc(db_session).check_velocity(_user(db_session), Decimal("200000.01"))
    assert e.value.reason == "per_tx"


def test_daily_amount_limit_counts_processing(db_session):
    user = _user(db_session)
    _tx(db_session, user, "150000.00", TransactionStatus.processing)
    _tx(db_session, user, "100000.00", TransactionStatus.pending)
    with pytest.raises(GiftCardLimitExceeded) as e:
        _svc(db_session).check_velocity(user, Decimal("50000.01"))
    assert e.value.reason == "daily_amount"
    _svc(db_session).check_velocity(user, Decimal("50000.00"))


def test_daily_count_limit(db_session):
    user = _user(db_session)
    for _ in range(5):
        _tx(db_session, user, "100.00")
    with pytest.raises(GiftCardLimitExceeded) as e:
        _svc(db_session).check_velocity(user, Decimal("100.00"))
    assert e.value.reason == "daily_count"


def test_failed_txs_not_counted(db_session):
    user = _user(db_session)
    for _ in range(5):
        _tx(db_session, user, "100000.00", TransactionStatus.failed)
    _tx(db_session, user, "100000.00", TransactionStatus.refunded)
    _svc(db_session).check_velocity(user, Decimal("100000.00"))


def test_old_txs_outside_window_not_counted(db_session):
    user = _user(db_session)
    for _ in range(5):
        _tx(db_session, user, "100000.00", hours_ago=25)
    _svc(db_session).check_velocity(user, Decimal("100000.00"))


def test_new_account_blocked(db_session):
    with pytest.raises(GiftCardLimitExceeded) as e:
        _svc(db_session).check_velocity(_user(db_session, age_hours=1), Decimal("1000.00"))
    assert e.value.reason == "account_age"
