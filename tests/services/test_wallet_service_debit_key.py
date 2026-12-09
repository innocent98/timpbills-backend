"""WalletService.debit idempotency key + ensure_wallet + projected headroom."""

from decimal import Decimal
from uuid import uuid4

import pytest

from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    TransactionStatus,
    TransactionType,
)
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.models.wallet_credit_key import WalletCreditKey
from app.services.wallet_service import (
    InsufficientBalance,
    WalletKeyAlreadyApplied,
    WalletService,
)


def _user(db, balance="1000.00", kyc=KycLevel.tier_1):
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="A B",
        password_hash="x",
        kyc_level=kyc,
    )
    db.add(u)
    db.commit()
    if balance is not None:
        db.add(Wallet(user_id=u.id, balance=Decimal(balance), balance_cap=Decimal("300000.00")))
        db.commit()
    return u


def test_debit_default_unchanged(db_session):
    u = _user(db_session)
    assert WalletService(db=db_session).debit(user_id=u.id, amount=Decimal("100")) == Decimal(
        "900.00"
    )


def test_debit_with_key_reserves_marker_and_no_commit(db_session):
    u = _user(db_session)
    svc = WalletService(db=db_session)
    svc.debit(user_id=u.id, amount=Decimal("100"), idempotency_key="k1", commit=False)
    db_session.rollback()
    assert db_session.query(WalletCreditKey).count() == 0
    assert db_session.query(Wallet).one().balance == Decimal("1000.00")


def test_debit_key_collision_no_double_debit(db_session):
    u = _user(db_session)
    svc = WalletService(db=db_session)
    svc.debit(user_id=u.id, amount=Decimal("100"), idempotency_key="k1")
    with pytest.raises(WalletKeyAlreadyApplied):
        svc.debit(user_id=u.id, amount=Decimal("100"), idempotency_key="k1")
    assert db_session.query(Wallet).one().balance == Decimal("900.00")


def test_debit_insufficient_still_raises_with_key(db_session):
    u = _user(db_session, balance="50.00")
    with pytest.raises(InsufficientBalance):
        WalletService(db=db_session).debit(user_id=u.id, amount=Decimal("100"), idempotency_key="k")
    assert db_session.query(WalletCreditKey).count() == 0


def test_ensure_wallet_flush_only(db_session):
    u = _user(db_session, balance=None)
    WalletService(db=db_session).ensure_wallet(u.id)
    db_session.rollback()
    assert db_session.query(Wallet).count() == 0


def test_projected_headroom_counts_queued_credits(db_session):
    u = _user(db_session, balance="1000.00")
    tx = Transaction(
        user_id=u.id,
        reference="r1",
        type=TransactionType.refund,
        status=TransactionStatus.processing,
        amount=Decimal("500"),
    )
    db_session.add(tx)
    db_session.commit()
    db_session.add(
        AnchorBookTransfer(
            user_id=u.id,
            transaction_id=tx.id,
            direction=BookDirection.credit,
            purpose=BookPurpose.refund,
            status=BookStatus.queued,
            amount_kobo=50_000,
            base_reference="r1-c",
        )
    )
    db_session.commit()
    # Tier 1 cap is 200000.00 since 2026-12-09 and is read live: the row's stored
    # 300000.00 is ignored. 200000 - 1000 balance - 500 queued credit.
    assert WalletService(db=db_session).projected_cap_headroom(u.id) == Decimal("198500.00")


def test_debit_lost_insert_race_rolls_back_and_raises(db_session, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    u = _user(db_session)
    svc = WalletService(db=db_session)
    real_flush = db_session.flush

    def boom(*a, **k):
        raise IntegrityError("x", {}, Exception("dup"))

    monkeypatch.setattr(db_session, "flush", boom)
    with pytest.raises(WalletKeyAlreadyApplied):
        svc.debit(user_id=u.id, amount=Decimal("100"), idempotency_key="k9", commit=False)
    monkeypatch.setattr(db_session, "flush", real_flush)
    assert db_session.query(Wallet).one().balance == Decimal("1000.00")
