"""book.transfer.* webhook for user to user (P2P) rows (phase 5, L11b)."""
# ruff: noqa: F811, F401

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.db.models._enums import (
    BookDirection,
    BookStatus,
    TransactionStatus,
    TransactionType,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.transaction import Transaction
from app.db.models.wallet import Wallet
from app.services.anchor_money_service import AnchorMoneyService, book_reference
from tests.api.test_webhooks_anchor_book import (  # noqa: F401  (fixtures)
    DEP,
    MASTER,
    PROBE,
    _book,
    _event,
    _post,
    _user,
    client,
    errors,
    fake,
    _flag_and_celery,
    _sqlite_real_savepoints,
)

DEP_B = "dep-acct-b"


def _recipient(db):
    from uuid import uuid4

    from app.db.models.user import KycLevel, User

    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Bola Ade",
        password_hash="x",
        kyc_level=KycLevel.tier_2,
    )
    db.add(u)
    db.commit()
    db.add(
        AnchorAccount(
            user_id=u.id,
            status=AnchorAccountStatus.active,
            deposit_account_id=DEP_B,
            account_number="5500000002",
        )
    )
    from app.db.models._enums import WalletProvider

    db.add(
        Wallet(
            user_id=u.id,
            balance=Decimal("100.00"),
            balance_cap=Decimal("300000.00"),
            provider=WalletProvider.anchor,
        )
    )
    db.commit()
    return u


def _staged(db, sender, recipient):
    """A pending P2P: sender tx pending, outbox row sending, nothing mirrored."""
    from uuid import uuid4

    from app.db.models._enums import BookPurpose

    tx = Transaction(
        user_id=sender.id,
        reference=f"TX{uuid4().hex[:12].upper()}",
        type=TransactionType.p2p_sent,
        status=TransactionStatus.pending,
        amount=Decimal("100.00"),
        fee=Decimal("0.00"),
        meta={"recipient_name": "Bola Ade", "paid_from": "anchor"},
    )
    db.add(tx)
    db.flush()
    row = AnchorBookTransfer(
        user_id=sender.id,
        counterparty_user_id=recipient.id,
        transaction_id=tx.id,
        direction=BookDirection.transfer,
        purpose=BookPurpose.p2p,
        status=BookStatus.sending,
        amount_kobo=10_000,
        base_reference=book_reference(tx.reference, BookDirection.transfer),
        last_attempt=1,
    )
    db.add(row)
    db.commit()
    row.created_at = datetime.now(UTC) - timedelta(minutes=5)  # past the too-young grace
    db.commit()
    return tx, row


def _bal(db, user):
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).one().balance


@pytest.fixture(autouse=True)
def _no_notify(monkeypatch):
    monkeypatch.setattr(
        AnchorMoneyService, "_dispatch_p2p_notifications", lambda self, a, b: None, raising=False
    )


@pytest.mark.asyncio
async def test_book_event_matches_p2p_row_and_settles(client, db_session, fake):
    sender = _user(db_session)
    recipient = _recipient(db_session)
    fake.set_balance(DEP_B, 10_000)
    tx, row = _staged(db_session, sender, recipient)
    t = await _book(fake, DEP, DEP_B, 10_000, f"{row.base_reference}-a1")
    r = await _post(client, _event(t.id, "book.transfer.successful"))
    assert r.status_code == 200
    assert _bal(db_session, sender) == Decimal("4900.00")
    assert _bal(db_session, recipient) == Decimal("200.00")
    db_session.expire_all()
    assert db_session.get(AnchorBookTransfer, row.id).status == BookStatus.completed
    assert db_session.get(Transaction, tx.id).status == TransactionStatus.success
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_received).count() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("swap", ["reversed", "foreign_dest", "foreign_source", "master"])
async def test_book_event_wrong_parties_alerts_no_money(
    client,
    db_session,
    fake,
    errors,
    swap,
):
    sender = _user(db_session)
    recipient = _recipient(db_session)
    fake.set_balance(DEP_B, 10_000)
    _tx, row = _staged(db_session, sender, recipient)
    src, dst = {
        "reversed": (DEP_B, DEP),
        "foreign_dest": (DEP, PROBE),
        "foreign_source": (PROBE, DEP_B),
        "master": (MASTER, DEP_B),
    }[swap]
    t = await _book(fake, src, dst, 10_000, f"{row.base_reference}-a1")
    await _post(client, _event(t.id, "book.transfer.successful"))
    assert _bal(db_session, sender) == Decimal("5000.00")
    assert _bal(db_session, recipient) == Decimal("100.00")
    db_session.expire_all()
    assert db_session.get(AnchorBookTransfer, row.id).status == BookStatus.sending
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_received).count() == 0
    assert any("anchor_book_unmatched" in e for e in errors)


@pytest.mark.asyncio
async def test_book_event_wrong_amount_alerts_no_money(client, db_session, fake, errors):
    sender = _user(db_session)
    recipient = _recipient(db_session)
    fake.set_balance(DEP_B, 10_000)
    _tx, row = _staged(db_session, sender, recipient)
    t = await _book(fake, DEP, DEP_B, 20_000, f"{row.base_reference}-a1")
    await _post(client, _event(t.id, "book.transfer.successful"))
    assert _bal(db_session, sender) == Decimal("5000.00")
    assert any("anchor_book_unmatched" in e for e in errors)


@pytest.mark.asyncio
async def test_user_to_user_without_row_still_unmatched(client, db_session, fake, errors):
    """A dashboard user to user transfer with no outbox row is never credited."""
    sender = _user(db_session)
    recipient = _recipient(db_session)
    fake.set_balance(DEP_B, 10_000)
    t = await _book(fake, DEP, DEP_B, 10_000, "dashboard-u2u-1")
    await _post(client, _event(t.id, "book.transfer.successful"))
    assert _bal(db_session, sender) == Decimal("5000.00")
    assert _bal(db_session, recipient) == Decimal("100.00")
    assert db_session.query(Transaction).count() == 0
    assert any("anchor_book_unmatched" in e for e in errors)
