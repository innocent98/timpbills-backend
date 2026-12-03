"""Reconcile refund branches never credit an Anchor mirror directly: the
Paystack abandoned / verify.failed branches and the VTPass bill reconciler all
route through ``credit_refund`` (processing refund + staged book transfer)."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.db.models._enums import (
    BookPurpose,
    BookStatus,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.payment import Payment, PaymentStatus
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.paystack.schemas import VerifyResponse
from tests.workers.test_reconcile_bills import (
    _failed,
    _FakeRequeryProvider,
    _run_reconcile_bills,
    _seed_bill,
)


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)


def _to_anchor(db, user_id) -> None:
    w = db.query(Wallet).filter(Wallet.user_id == user_id).one()
    w.provider = WalletProvider.anchor
    db.add(
        AnchorAccount(
            user_id=user_id,
            status=AnchorAccountStatus.active,
            deposit_account_id=f"dep-{user_id}",
            account_number=f"55{uuid.uuid4().int % 10**8:08d}",
        )
    )
    db.commit()


def _seed_card_outbound(db, *, provider=WalletProvider.anchor, age=timedelta(minutes=5)):
    user = User(
        id=uuid.uuid4(),
        email=f"rc-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="Rc Test",
        password_hash="x",
        is_active=True,
    )
    db.add(user)
    db.flush()
    db.add(
        Wallet(
            id=uuid.uuid4(),
            user_id=user.id,
            balance=Decimal("0.00"),
            balance_cap=Decimal("300000.00"),
        )
    )
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        reference=f"TMP-RCN-{uuid.uuid4().hex[:6]}",
        type=TransactionType.airtime,
        status=TransactionStatus.processing,
        amount=Decimal("1000.00"),
        fee=Decimal("0.00"),
        currency="NGN",
    )
    db.add(tx)
    db.flush()
    pay = Payment(
        id=uuid.uuid4(),
        transaction_id=tx.id,
        provider="paystack",
        provider_reference=f"ref_rc_{uuid.uuid4().hex[:8]}",
        status=PaymentStatus.pending,
    )
    db.add(pay)
    db.commit()
    pay.created_at = datetime.now(UTC) - age
    tx.created_at = datetime.now(UTC) - age
    db.commit()
    if provider == WalletProvider.anchor:
        _to_anchor(db, user.id)
    return user, tx, pay


def _run_payments(db_session, client) -> dict:
    from app.workers.tasks import reconcile_tasks as rt

    original_close = db_session.close
    db_session.close = lambda: None
    try:
        with (
            patch.object(rt, "SessionLocal", lambda: db_session),
            patch.object(rt, "select_paystack_client", lambda: client),
        ):
            return rt.reconcile_pending_payments()
    finally:
        db_session.close = original_close


class _FailedVerify:
    async def verify(self, *, reference: str):
        return VerifyResponse(reference=reference, status="failed", amount=Decimal("1000.00"))


def _balance(db, user) -> Decimal:
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).one().balance


def test_verify_failed_branch_on_anchor_wallet_stages_refund(db_session):
    user, tx, _ = _seed_card_outbound(db_session)
    result = _run_payments(db_session, _FailedVerify())
    assert result["settled"] == 1
    db_session.expire_all()
    (refund,) = db_session.query(Transaction).filter_by(type=TransactionType.refund).all()
    assert refund.status is TransactionStatus.processing
    assert refund.amount == Decimal("1000.00")
    (row,) = db_session.query(AnchorBookTransfer).all()
    assert row.transaction_id == refund.id and row.purpose is BookPurpose.refund
    assert row.status is BookStatus.queued
    assert _balance(db_session, user) == Decimal("0.00")  # never a bare mirror credit


def test_abandoned_branch_on_anchor_wallet_stages_refund(db_session):
    user, tx, _ = _seed_card_outbound(db_session, age=timedelta(hours=25))
    result = _run_payments(db_session, _FailedVerify())
    assert result["abandoned"] == 1
    assert db_session.query(AnchorBookTransfer).count() == 1
    assert _balance(db_session, user) == Decimal("0.00")


def test_verify_failed_branch_on_paystack_wallet_credits_directly(db_session):
    user, tx, _ = _seed_card_outbound(db_session, provider=WalletProvider.paystack)
    _run_payments(db_session, _FailedVerify())
    db_session.expire_all()
    (refund,) = db_session.query(Transaction).filter_by(type=TransactionType.refund).all()
    assert refund.status is TransactionStatus.success
    assert _balance(db_session, user) == Decimal("1000.00")
    assert db_session.query(AnchorBookTransfer).count() == 0


def test_reconcile_bills_failed_on_anchor_wallet_stages_and_does_not_use_api_redis(
    db_session, monkeypatch
):
    """The bill reconciler runs inside its own asyncio.run loop, so it must not
    build BillService from the API's process-wide Redis singleton (bound to
    another loop). It gets its own client per run."""
    import app.api.deps as deps

    def _boom():
        raise AssertionError("reconcile must not use the API's shared Redis singleton")

    monkeypatch.setattr(deps, "get_redis", _boom)
    tx = _seed_bill(db_session, amount=Decimal("500.00"))
    _to_anchor(db_session, tx.user_id)
    provider = _FakeRequeryProvider()
    provider.set_response(tx.reference, _failed(tx.reference, Decimal("500.00")))

    result = _run_reconcile_bills(db_session, provider)

    assert result["settled"] == 1
    db_session.expire_all()
    (refund,) = db_session.query(Transaction).filter_by(type=TransactionType.refund).all()
    assert refund.status is TransactionStatus.processing
    assert db_session.query(AnchorBookTransfer).count() == 1
    w = db_session.query(Wallet).filter_by(user_id=tx.user_id).one()
    assert w.balance == Decimal("4500.00")
