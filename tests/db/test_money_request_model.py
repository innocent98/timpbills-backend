from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.models._enums import MoneyRequestStatus
from app.db.models.money_request import MoneyRequest
from tests.db._p2p_helpers import make_user


def _req(requester, payee, **kw):
    base = {
        "requester_id": requester.id,
        "payee_id": payee.id,
        "amount": Decimal("500.00"),
        "expires_at": datetime.now(UTC) + timedelta(days=7),
    }
    base.update(kw)
    return MoneyRequest(**base)


def test_money_request_cannot_target_self(db_session):
    u = make_user(db_session)
    db_session.add(_req(u, u))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_money_request_amount_positive(db_session):
    a, b = make_user(db_session), make_user(db_session)
    db_session.add(_req(a, b, amount=Decimal("0")))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_money_request_status_default_pending(db_session):
    a, b = make_user(db_session), make_user(db_session)
    r = _req(a, b)
    db_session.add(r)
    db_session.commit()
    db_session.refresh(r)
    assert r.status == MoneyRequestStatus.pending
    assert r.id is not None
    assert r.resolved_at is None
    assert r.pay_transaction_id is None
