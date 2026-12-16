"""MoneyRequestService: lock, lazy expiry, stale-link handling, view."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.db.models._enums import MoneyRequestStatus, TransactionStatus, TransactionType
from app.db.models.money_request import MoneyRequest
from app.db.models.transaction import Transaction
from app.services.anchor_money_errors import PurchaseInFlight, RequestNotOpen
from app.services.money_request_service import MoneyRequestService, RequestNotFound
from tests.services.test_p2p_recipient_service import make_user


def _req(db, requester, payee, **kw):
    req = MoneyRequest(
        requester_id=requester.id,
        payee_id=payee.id,
        amount=Decimal("100.00"),
        status=kw.pop("status", MoneyRequestStatus.pending),
        expires_at=kw.pop("expires_at", datetime.now(UTC) + timedelta(days=7)),
        **kw,
    )
    db.add(req)
    db.commit()
    return req


def _tx(db, user, status):
    tx = Transaction(
        user_id=user.id,
        reference=f"TMPT-{status.value}-{user.id}",
        type=TransactionType.p2p_sent,
        status=status,
        amount=Decimal("100.00"),
        meta={},
    )
    db.add(tx)
    db.commit()
    return tx


@pytest.fixture
def parties(db_session):
    return make_user(db_session), make_user(db_session)


def test_lock_returns_pending_request_for_payee(db_session, parties):
    a, b = parties
    req = _req(db_session, a, b)
    svc = MoneyRequestService(db_session, None)
    rid = req.id
    got = svc.lock_for_payment(b, str(rid))
    assert not db_session.in_transaction()
    assert got.id == rid


def test_lock_refuses_non_payee_and_garbage_id(db_session, parties):
    a, b = parties
    req = _req(db_session, a, b)
    svc = MoneyRequestService(db_session, None)
    with pytest.raises(RequestNotFound):
        svc.lock_for_payment(a, str(req.id))
    with pytest.raises(RequestNotFound):
        svc.lock_for_payment(b, "nope")


def test_lock_flips_expired_and_commits(db_session, parties):
    a, b = parties
    req = _req(db_session, a, b, expires_at=datetime.now(UTC) - timedelta(seconds=1))
    svc = MoneyRequestService(db_session, None)
    with pytest.raises(RequestNotOpen):
        svc.lock_for_payment(b, str(req.id))
    db_session.expire_all()
    assert db_session.get(MoneyRequest, req.id).status == MoneyRequestStatus.expired


def test_lock_pending_link_is_in_flight_and_failed_link_is_cleared(db_session, parties):
    a, b = parties
    pending = _tx(db_session, b, TransactionStatus.pending)
    req = _req(db_session, a, b, pay_transaction_id=pending.id)
    svc = MoneyRequestService(db_session, None)
    with pytest.raises(PurchaseInFlight):
        svc.lock_for_payment(b, str(req.id))
    pending.status = TransactionStatus.failed
    db_session.commit()
    got = svc.lock_for_payment(b, str(req.id))
    assert got.requester_id == a.id
    db_session.expire_all()
    assert db_session.get(MoneyRequest, req.id).pay_transaction_id is None


def test_expired_with_payment_in_flight_is_kept_alive(db_session, parties):
    a, b = parties
    pending = _tx(db_session, b, TransactionStatus.pending)
    req = _req(
        db_session,
        a,
        b,
        pay_transaction_id=pending.id,
        expires_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    svc = MoneyRequestService(db_session, None)
    with pytest.raises(PurchaseInFlight):
        svc.lock_for_payment(b, str(req.id))
    db_session.expire_all()
    assert db_session.get(MoneyRequest, req.id).status == MoneyRequestStatus.pending
