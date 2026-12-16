from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    MoneyRequestStatus,
    TransactionType,
    TransferReportReason,
    TransferReportStatus,
)
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from tests.db._p2p_helpers import make_tx, make_user


def _bt(user, tx, **kw):
    base = {
        "user_id": user.id,
        "transaction_id": tx.id,
        "direction": BookDirection.transfer,
        "purpose": BookPurpose.p2p,
        "status": BookStatus.queued,
        "amount_kobo": 10000,
        "base_reference": f"bt_{uuid4().hex}",
    }
    base.update(kw)
    return AnchorBookTransfer(**base)


def test_new_enum_members_present():
    assert TransactionType.p2p_sent.value == "p2p_sent"
    assert TransactionType.p2p_received.value == "p2p_received"
    assert BookDirection.transfer.value == "transfer"
    assert BookPurpose.p2p.value == "p2p"
    assert {m.value for m in MoneyRequestStatus} == {
        "pending",
        "paid",
        "declined",
        "cancelled",
        "expired",
    }
    assert {m.value for m in TransferReportReason} == {
        "wrong_person",
        "wrong_amount",
        "suspicious",
        "other",
    }
    assert {m.value for m in TransferReportStatus} == {
        "open",
        "investigating",
        "awaiting_recipient",
        "resolved",
    }


def test_transfer_row_requires_counterparty(db_session):
    u = make_user(db_session)
    tx = make_tx(db_session, u)
    db_session.add(_bt(u, tx))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_counterparty_cannot_equal_user(db_session):
    u = make_user(db_session)
    tx = make_tx(db_session, u)
    db_session.add(_bt(u, tx, counterparty_user_id=u.id))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_transfer_row_with_counterparty_inserts(db_session):
    a, b = make_user(db_session), make_user(db_session)
    tx = make_tx(db_session, a)
    rtx = make_tx(db_session, b, TransactionType.p2p_received)
    db_session.add(_bt(a, tx, counterparty_user_id=b.id, recipient_transaction_id=rtx.id))
    db_session.commit()


def test_one_transfer_row_per_sender_tx(db_session):
    a, b = make_user(db_session), make_user(db_session)
    tx = make_tx(db_session, a)
    db_session.add(_bt(a, tx, counterparty_user_id=b.id))
    db_session.commit()
    db_session.add(_bt(a, tx, counterparty_user_id=b.id))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_non_transfer_rows_unchanged(db_session):
    u = make_user(db_session)
    tx = make_tx(db_session, u, TransactionType.airtime)
    row = _bt(u, tx, direction=BookDirection.debit, purpose=BookPurpose.purchase)
    db_session.add(row)
    db_session.commit()
    assert row.counterparty_user_id is None
    assert row.recipient_transaction_id is None
