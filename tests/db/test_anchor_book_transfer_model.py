from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    TransactionType,
)
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.transaction import Transaction
from app.db.models.user import User


def _user(db):
    s = uuid4().hex[:8]
    u = User(
        email=f"bt_{s}@example.com",
        phone=f"+234803{s[:7]}",
        full_name="Book Transfer",
        password_hash="x",
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _tx(db, user):
    tx = Transaction(
        user_id=user.id,
        reference=f"ref_{uuid4().hex}",
        type=TransactionType.airtime,
        amount=Decimal("100.00"),
    )
    db.add(tx)
    db.commit()
    db.refresh(tx)
    return tx


def _bt(user, tx, **kw):
    base = {
        "user_id": user.id,
        "transaction_id": tx.id,
        "direction": BookDirection.debit,
        "purpose": BookPurpose.purchase,
        "status": BookStatus.queued,
        "amount_kobo": 10000,
        "base_reference": f"bt_{uuid4().hex}",
    }
    base.update(kw)
    return AnchorBookTransfer(**base)


def test_enums_and_defaults(db_session):
    assert TransactionType.reward.value == "reward"
    assert TransactionType.reward_clawback.value == "reward_clawback"
    assert {d.value for d in BookDirection} == {"debit", "credit", "transfer"}
    assert {p.value for p in BookPurpose} == {
        "purchase",
        "refund",
        "reward",
        "clawback",
        "external",
        "p2p",
        "fee",
        "migration",
        "dva_forward",
    }
    assert {s.value for s in BookStatus} == {
        "queued",
        "sending",
        "completed",
        "failed",
        "late_completed",
    }
    u = _user(db_session)
    row = _bt(u, _tx(db_session, u))
    db_session.add(row)
    db_session.commit()
    db_session.refresh(row)
    assert row.last_attempt == 0
    assert row.anchor_transfer_id is None


def test_base_reference_unique(db_session):
    u = _user(db_session)
    db_session.add(_bt(u, _tx(db_session, u), base_reference="dup"))
    db_session.commit()
    db_session.add(_bt(u, _tx(db_session, u), base_reference="dup"))
    with pytest.raises(IntegrityError):
        db_session.commit()


def test_one_row_per_tx_and_direction(db_session):
    u = _user(db_session)
    tx = _tx(db_session, u)
    db_session.add(_bt(u, tx))
    db_session.commit()
    db_session.add(_bt(u, tx))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
    db_session.add(_bt(u, tx, direction=BookDirection.credit))
    db_session.commit()


@pytest.mark.parametrize("amount", [0, -5])
def test_amount_must_be_positive(db_session, amount):
    u = _user(db_session)
    db_session.add(_bt(u, _tx(db_session, u), amount_kobo=amount))
    with pytest.raises(IntegrityError):
        db_session.commit()


def test_anchor_transfer_id_unique_when_set(db_session):
    u = _user(db_session)
    db_session.add(_bt(u, _tx(db_session, u), anchor_transfer_id="t1"))
    db_session.add(_bt(u, _tx(db_session, u)))
    db_session.add(_bt(u, _tx(db_session, u)))
    db_session.commit()  # multiple NULLs are fine
    db_session.add(_bt(u, _tx(db_session, u), anchor_transfer_id="t1"))
    with pytest.raises(IntegrityError):
        db_session.commit()
