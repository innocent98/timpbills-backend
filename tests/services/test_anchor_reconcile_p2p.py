"""L11a: a sending P2P row pauses reconciliation for BOTH parties."""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_balance_drift import AnchorBalanceDrift
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.integrations.anchor.fake import FakeAnchorClient
from app.services.anchor_reconcile_service import AnchorReconcileService, ReconcileOutcome

NOW = datetime(2026, 12, 8, 10, 30, tzinfo=UTC)


def _party(db, dep, balance="1000.00"):
    user = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Obi",
        password_hash="x",
        kyc_level=KycLevel.tier_2,
    )
    db.add(user)
    db.commit()
    acct = AnchorAccount(
        user_id=user.id,
        status=AnchorAccountStatus.active,
        deposit_account_id=dep,
        account_number=f"55{uuid4().int % 10**8:08d}",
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


def _p2p_row(db, sender, recipient, status=BookStatus.sending):
    tx = Transaction(
        user_id=sender.id,
        reference=f"ref-{uuid4().hex[:12]}",
        type=TransactionType.p2p_sent,
        status=TransactionStatus.pending,
        amount=Decimal("100.00"),
        fee=Decimal("0.00"),
    )
    db.add(tx)
    db.flush()
    row = AnchorBookTransfer(
        user_id=sender.id,
        counterparty_user_id=recipient.id,
        transaction_id=tx.id,
        direction=BookDirection.transfer,
        purpose=BookPurpose.p2p,
        status=status,
        amount_kobo=10_000,
        base_reference=f"bk-{uuid4().hex[:12]}",
    )
    db.add(row)
    db.commit()
    return row


def _run(db, fake, acct):
    return asyncio.run(AnchorReconcileService(db, fake, now=lambda: NOW).reconcile_account(acct.id))


def _fake(**balances):
    fake = FakeAnchorClient()
    for dep, kobo in balances.items():
        fake.set_balance(dep.replace("_", "-"), kobo)
    return fake


def test_reconcile_skips_recipient_while_row_sending(db_session):
    sender, _sa = _party(db_session, "dep-a")
    recipient, racct = _party(db_session, "dep-b")
    _p2p_row(db_session, sender, recipient)
    # Anchor already moved 100 naira to the recipient; the mirror has not.
    out = _run(db_session, _fake(dep_b=110_000), racct)
    assert out is ReconcileOutcome.skipped_in_flight
    db_session.expire_all()
    assert db_session.get(AnchorAccount, racct.id).reconciled_at is None
    assert db_session.query(AnchorBalanceDrift).count() == 0


def test_reconcile_skips_sender_while_row_sending(db_session):
    sender, sacct = _party(db_session, "dep-a")
    recipient, _ra = _party(db_session, "dep-b")
    _p2p_row(db_session, sender, recipient)
    out = _run(db_session, _fake(dep_a=90_000), sacct)
    assert out is ReconcileOutcome.skipped_in_flight
    assert db_session.query(AnchorBalanceDrift).count() == 0


def test_reconcile_no_false_overcredit_mid_p2p(db_session):
    """Both parties skipped mid-flight: no drift row of any kind appears."""
    sender, sacct = _party(db_session, "dep-a")
    recipient, racct = _party(db_session, "dep-b")
    _p2p_row(db_session, sender, recipient)
    fake = _fake(dep_a=90_000, dep_b=110_000)
    assert _run(db_session, fake, sacct) is ReconcileOutcome.skipped_in_flight
    assert _run(db_session, fake, racct) is ReconcileOutcome.skipped_in_flight
    assert db_session.query(AnchorBalanceDrift).count() == 0


def test_reconcile_compares_recipient_when_row_finished(db_session):
    sender, _sa = _party(db_session, "dep-a")
    recipient, racct = _party(db_session, "dep-b")
    _p2p_row(db_session, sender, recipient, status=BookStatus.completed)
    assert _run(db_session, _fake(dep_b=110_000), racct) is ReconcileOutcome.drift_suspect
