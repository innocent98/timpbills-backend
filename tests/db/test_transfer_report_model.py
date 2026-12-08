from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.models._enums import TransferReportReason, TransferReportStatus
from app.db.models.money_request import MoneyRequest
from app.db.models.transfer_report import TransferReport
from tests.db._p2p_helpers import make_tx, make_user


def _rep(user, **kw):
    base = {"reporter_user_id": user.id, "reason": TransferReportReason.other}
    base.update(kw)
    return TransferReport(**base)


def _mreq(db, a, b):
    r = MoneyRequest(
        requester_id=a.id,
        payee_id=b.id,
        amount=Decimal("100.00"),
        expires_at=datetime.now(UTC) + timedelta(days=7),
    )
    db.add(r)
    db.commit()
    return r


def test_transfer_report_needs_exactly_one_target(db_session):
    a, b = make_user(db_session), make_user(db_session)
    tx = make_tx(db_session, a)
    req = _mreq(db_session, b, a)
    db_session.add(_rep(a))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
    db_session.add(_rep(a, transaction_id=tx.id, money_request_id=req.id))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
    ok = _rep(a, transaction_id=tx.id)
    db_session.add(ok)
    db_session.commit()
    assert ok.status == TransferReportStatus.open


def test_one_open_report_per_user_per_transaction(db_session):
    a, b = make_user(db_session), make_user(db_session)
    tx = make_tx(db_session, a)
    first = _rep(a, transaction_id=tx.id)
    db_session.add(first)
    db_session.commit()
    db_session.add(_rep(a, transaction_id=tx.id))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
    # another user may report the same transaction
    db_session.add(_rep(b, transaction_id=tx.id))
    db_session.commit()
    # a resolved report does not block a new one
    first.status = TransferReportStatus.resolved
    db_session.commit()
    db_session.add(_rep(a, transaction_id=tx.id))
    db_session.commit()


def test_one_open_report_per_user_per_request(db_session):
    a, b = make_user(db_session), make_user(db_session)
    req = _mreq(db_session, a, b)
    first = _rep(b, money_request_id=req.id)
    db_session.add(first)
    db_session.commit()
    db_session.add(_rep(b, money_request_id=req.id))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
    first.status = TransferReportStatus.resolved
    db_session.commit()
    db_session.add(_rep(b, money_request_id=req.id))
    db_session.commit()
