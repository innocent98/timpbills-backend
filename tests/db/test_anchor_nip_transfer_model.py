from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    NipStatus,
    TransactionType,
)
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.anchor_counterparty import AnchorCounterparty
from app.db.models.anchor_nip_transfer import AnchorNipTransfer
from tests.db._p2p_helpers import make_tx, make_user


def _cp(db):
    cp = AnchorCounterparty(
        bank_code="000014",
        account_number=uuid4().hex[:10],
        account_name="TEST NAME",
        anchor_counterparty_id=f"cp_{uuid4().hex}",
    )
    db.add(cp)
    db.commit()
    return cp


def _row(db, user, tx, cp, **kw):
    base = {
        "user_id": user.id,
        "transaction_id": tx.id,
        "counterparty_id": cp.id,
        "amount_kobo": 500000,
        "fee_kobo": 0,
        "levy_kobo": 0,
        "base_reference": f"nip_{uuid4().hex}",
        "status": NipStatus.sending,
    }
    base.update(kw)
    return AnchorNipTransfer(**base)


def test_new_enum_members_present():
    assert TransactionType.bank_transfer.value == "bank_transfer"
    assert TransactionType.transfer_fee.value == "transfer_fee"
    assert TransactionType.levy.value == "levy"
    assert BookPurpose.fee.value == "fee"
    assert {m.value for m in NipStatus} == {
        "sending",
        "pending",
        "successful",
        "failed",
        "reversed",
    }


def test_nip_row_one_per_transaction(db_session):
    u = make_user(db_session)
    tx = make_tx(db_session, u, TransactionType.bank_transfer)
    cp = _cp(db_session)
    db_session.add(_row(db_session, u, tx, cp))
    db_session.commit()
    db_session.add(_row(db_session, u, tx, cp))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "kw",
    [{"amount_kobo": 0}, {"fee_kobo": -1}, {"levy_kobo": -1}],
)
def test_nip_amount_positive_fee_levy_non_negative(db_session, kw):
    u = make_user(db_session)
    tx = make_tx(db_session, u, TransactionType.bank_transfer)
    cp = _cp(db_session)
    db_session.add(_row(db_session, u, tx, cp, **kw))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_anchor_transfer_id_unique_when_set(db_session):
    u = make_user(db_session)
    cp = _cp(db_session)
    # two rows with NULL anchor_transfer_id are fine
    for _ in range(2):
        tx = make_tx(db_session, u, TransactionType.bank_transfer)
        db_session.add(_row(db_session, u, tx, cp))
    db_session.commit()
    tx1 = make_tx(db_session, u, TransactionType.bank_transfer)
    tx2 = make_tx(db_session, u, TransactionType.bank_transfer)
    db_session.add(_row(db_session, u, tx1, cp, anchor_transfer_id="tr_1"))
    db_session.commit()
    db_session.add(_row(db_session, u, tx2, cp, anchor_transfer_id="tr_1"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_existing_book_rows_unchanged(db_session):
    u = make_user(db_session)
    tx = make_tx(db_session, u, TransactionType.airtime)
    row = AnchorBookTransfer(
        user_id=u.id,
        transaction_id=tx.id,
        direction=BookDirection.debit,
        purpose=BookPurpose.purchase,
        status=BookStatus.queued,
        amount_kobo=10000,
        base_reference=f"bt_{uuid4().hex}",
    )
    db_session.add(row)
    db_session.commit()
    assert row.counterparty_user_id is None
    assert row.recipient_transaction_id is None
