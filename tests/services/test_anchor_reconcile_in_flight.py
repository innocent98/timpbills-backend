"""L13: the reconciler skips an account with an in-flight outbox movement."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from loguru import logger
from sqlalchemy import event

from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    MigrationStatus,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_balance_drift import AnchorBalanceDrift
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.anchor_wallet_migration import AnchorWalletMigration
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.integrations.anchor.fake import FakeAnchorClient
from app.services.anchor_reconcile_service import AnchorReconcileService, ReconcileOutcome

DEP = "dep-acct-0001"
NOW = datetime(2026, 12, 3, 10, 30, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _sqlite_real_savepoints(db_session):
    engine = db_session.get_bind()
    raw = engine.raw_connection()
    raw.driver_connection.isolation_level = None
    raw.close()

    @event.listens_for(engine, "begin")
    def _begin(conn):
        conn.exec_driver_sql("BEGIN")

    yield
    event.remove(engine, "begin", _begin)


@pytest.fixture
def log_lines():
    records: list[tuple[str, str]] = []
    sink = logger.add(
        lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG"
    )
    yield records
    logger.remove(sink)


def _setup(db, *, balance="1000.00"):
    user = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Grace Obi",
        password_hash="x",
        kyc_level=KycLevel.tier_1,
    )
    db.add(user)
    db.commit()
    acct = AnchorAccount(
        user_id=user.id,
        status=AnchorAccountStatus.active,
        deposit_account_id=DEP,
        account_number="5500000001",
        reconciled_at=None,
    )
    db.add(acct)
    db.add(
        Wallet(
            user_id=user.id,
            balance=Decimal(balance),
            balance_cap=Decimal("300000.00"),
            provider=WalletProvider.anchor,
        )
    )
    db.commit()
    return user, acct


def _row(db, user, status, *, age_s=0, direction=BookDirection.debit):
    tx = Transaction(
        user_id=user.id,
        reference=f"ref-{uuid4().hex[:12]}",
        type=TransactionType.airtime,
        status=TransactionStatus.processing,
        amount=Decimal("100.00"),
        fee=Decimal("0.00"),
    )
    db.add(tx)
    db.flush()
    row = AnchorBookTransfer(
        user_id=user.id,
        transaction_id=tx.id,
        direction=direction,
        purpose=BookPurpose.purchase,
        status=status,
        amount_kobo=10_000,
        base_reference=f"bk-{uuid4().hex[:12]}",
        created_at=NOW - timedelta(seconds=age_s),
    )
    db.add(row)
    db.commit()
    return row


def _run(db, fake, acct):
    return asyncio.run(AnchorReconcileService(db, fake, now=lambda: NOW).reconcile_account(acct.id))


def _fake(kobo):
    fake = FakeAnchorClient()
    fake.set_balance(DEP, kobo)
    return fake


def test_reconcile_skips_account_with_sending_row(db_session):
    user, acct = _setup(db_session)
    _row(db_session, user, BookStatus.sending)
    assert _run(db_session, _fake(90_000), acct) is ReconcileOutcome.skipped_in_flight
    db_session.expire_all()
    assert db_session.get(AnchorAccount, acct.id).reconciled_at is None
    assert db_session.query(AnchorBalanceDrift).filter_by(user_id=user.id).count() == 0


def test_reconcile_compares_when_queued_row_is_old(db_session):
    """A queued row never has an Anchor movement in flight: no skip, however old."""
    user, acct = _setup(db_session)
    _row(db_session, user, BookStatus.queued, age_s=3600)
    assert _run(db_session, _fake(90_000), acct) is ReconcileOutcome.drift_suspect


def test_reconcile_compares_when_queued_row_is_fresh(db_session):
    user, acct = _setup(db_session)
    _row(db_session, user, BookStatus.queued, age_s=5)
    assert _run(db_session, _fake(90_000), acct) is ReconcileOutcome.drift_suspect


def test_reconcile_compares_when_rows_are_terminal(db_session):
    user, acct = _setup(db_session)
    _row(db_session, user, BookStatus.completed, age_s=500)
    _row(db_session, user, BookStatus.failed, age_s=500)
    assert _run(db_session, _fake(100_000), acct) is ReconcileOutcome.matched
    db_session.expire_all()
    assert db_session.get(AnchorAccount, acct.id).reconciled_at is not None


def test_reconcile_no_overcredit_alarm_mid_purchase(db_session, log_lines):
    """Anchor already debited, mirror not yet (or the reverse): two passes
    mid-movement raise no drift row and no ERROR."""
    user, acct = _setup(db_session)
    _row(db_session, user, BookStatus.sending)
    fake = _fake(90_000)
    assert _run(db_session, fake, acct) is ReconcileOutcome.skipped_in_flight
    assert _run(db_session, fake, acct) is ReconcileOutcome.skipped_in_flight
    assert db_session.query(AnchorBalanceDrift).filter_by(user_id=user.id).count() == 0
    assert not [m for lvl, m in log_lines if lvl == "ERROR"]


def test_reconcile_skips_staged_migration(db_session):
    """Phase 7 L19: while a migration is staged the mirror holds the balance
    and Anchor does not yet, in EVERY outbox state (a retrying credit sits in
    ``queued``, which the ``sending`` check alone would compare and alarm on)."""
    user, acct = _setup(db_session)
    row = _row(db_session, user, BookStatus.queued, age_s=3600, direction=BookDirection.credit)
    db_session.add(
        AnchorWalletMigration(
            user_id=user.id,
            amount_kobo=100_000,
            book_transfer_id=row.id,
            status=MigrationStatus.staged,
        )
    )
    db_session.commit()
    assert _run(db_session, _fake(0), acct) is ReconcileOutcome.skipped_in_flight
    assert db_session.query(AnchorBalanceDrift).filter_by(user_id=user.id).count() == 0
    # once completed, the balances are compared again
    db_session.query(AnchorWalletMigration).update({"status": MigrationStatus.completed})
    db_session.commit()
    assert _run(db_session, _fake(0), acct) is ReconcileOutcome.drift_suspect
