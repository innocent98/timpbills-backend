# ruff: noqa: F811  (the shared `client` fixture is imported from test_webhooks_dva)
"""Phase 7 L11: a late Paystack DVA credit for an Anchor wallet is forwarded
through Master. The mirror is credited only when Anchor confirms."""

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fakeredis.aioredis import FakeRedis

from app.core.config import settings
from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    MigrationStatus,
    SpendLockReason,
    TransactionStatus,
    TransactionType,
    VirtualAccountStatus,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.anchor_wallet_migration import AnchorWalletMigration
from app.db.models.transaction import Transaction
from app.db.models.wallet import Wallet
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.paystack.fake import dva_charge_event
from app.services.anchor_money_service import AnchorMoneyService, SettleOutcome
from tests.api.test_webhooks_dva import _post, _seed_va, client  # noqa: F401

DEP = "dep-acct-0001"
MASTER = "master-acct-0001"
ACCT = "9988776655"


@pytest.fixture
def sink(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    from app.workers.tasks import anchor_tasks, notification_tasks

    sent: list[str] = []
    pushes: list[dict] = []
    monkeypatch.setattr(
        anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: sent.append(rid)
    )
    monkeypatch.setattr(notification_tasks, "dispatch_delay", lambda **kw: pushes.append(kw))
    return SimpleNamespace(sent=sent, pushes=pushes)


async def _setup(db, client, *, provider, balance="0.00"):
    user, headers, va = await _seed_va(db, client, status=VirtualAccountStatus.active)
    va.account_number = ACCT
    w = db.query(Wallet).filter(Wallet.user_id == user.id).first()
    if w is None:
        w = Wallet(user_id=user.id, balance_cap=Decimal("300000.00"))
        db.add(w)
    w.balance = Decimal(balance)
    w.provider = provider
    w.balance_cap = Decimal("300000.00")
    db.add(
        AnchorAccount(
            user_id=user.id,
            status=AnchorAccountStatus.active,
            deposit_account_id=DEP,
            account_number="5500000001",
        )
    )
    db.commit()
    fake = FakeAnchorClient()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(DEP, 0)
    fake.set_balance(MASTER, 100_000_000)
    money = AnchorMoneyService(db, fake, FakeRedis(decode_responses=True))
    return SimpleNamespace(db=db, user=user, fake=fake, money=money)


def _wallet(e):
    e.db.expire_all()
    return e.db.query(Wallet).filter(Wallet.user_id == e.user.id).one()


def _books(e):
    e.db.expire_all()
    return e.db.query(AnchorBookTransfer).filter_by(user_id=e.user.id).all()


def _fundings(e):
    e.db.expire_all()
    return (
        e.db.query(Transaction)
        .filter_by(user_id=e.user.id, type=TransactionType.wallet_funding)
        .all()
    )


@pytest.mark.asyncio
async def test_anchor_wallet_dva_credit_stages_forward_tx_processing_no_mirror(
    db_session, client, sink
):
    e = await _setup(db_session, client, provider=WalletProvider.anchor, balance="100.00")
    r = await _post(
        client, dva_charge_event(account_number=ACCT, amount_kobo=500000, event_id="fwd_1")
    )
    assert r.status_code == 200
    assert _wallet(e).balance == Decimal("100.00")  # mirror untouched until Anchor confirms
    (tx,) = _fundings(e)
    assert tx.status == TransactionStatus.processing
    assert tx.meta["funding_channel"] == "dedicated_nuban"
    assert tx.meta["forwarded_to_anchor"] is True
    (book,) = _books(e)
    assert book.purpose == BookPurpose.dva_forward and book.direction == BookDirection.credit
    assert book.status == BookStatus.queued and book.amount_kobo == 500_000
    assert sink.sent == [str(book.id)]  # sent only after the commit
    assert sink.pushes == []  # no "funded" push before Anchor confirms


@pytest.mark.asyncio
async def test_forward_completion_credits_mirror_once_and_pushes(db_session, client, sink):
    e = await _setup(db_session, client, provider=WalletProvider.anchor, balance="100.00")
    await _post(client, dva_charge_event(account_number=ACCT, amount_kobo=500000, event_id="fwd_2"))
    (book,) = _books(e)
    assert await e.money.settle(book.id) is SettleOutcome.completed
    assert _wallet(e).balance == Decimal("5100.00")
    (tx,) = _fundings(e)
    assert tx.status == TransactionStatus.success
    assert e.fake._balances[DEP] == 500_000
    assert [p["event"].value for p in sink.pushes] == ["wallet_funded"]
    (done,) = _books(e)
    assert done.status == BookStatus.completed
    # a second settle never credits again
    assert await e.money.settle(book.id) is SettleOutcome.already_applied
    assert _wallet(e).balance == Decimal("5100.00")
    assert len(sink.pushes) == 1


@pytest.mark.asyncio
async def test_paystack_wallet_unchanged(db_session, client, sink):
    e = await _setup(db_session, client, provider=WalletProvider.paystack, balance="100.00")
    r = await _post(
        client, dva_charge_event(account_number=ACCT, amount_kobo=500000, event_id="fwd_3")
    )
    assert r.status_code == 200
    assert _wallet(e).balance == Decimal("5100.00")
    (tx,) = _fundings(e)
    assert tx.status == TransactionStatus.success
    assert "forwarded_to_anchor" not in (tx.meta or {})
    assert _books(e) == [] and sink.sent == []


@pytest.mark.asyncio
async def test_replayed_paystack_event_no_second_forward(db_session, client, sink):
    e = await _setup(db_session, client, provider=WalletProvider.anchor)
    ev = dva_charge_event(account_number=ACCT, amount_kobo=500000, event_id="fwd_4")
    await _post(client, ev)
    await _post(client, ev)
    assert len(_books(e)) == 1 and len(_fundings(e)) == 1 and len(sink.sent) == 1


@pytest.mark.asyncio
async def test_dva_credit_during_staged_migration_forwards_separately(db_session, client, sink):
    e = await _setup(db_session, client, provider=WalletProvider.anchor, balance="2000.00")
    # a migration is staged for the 2,000 already in the mirror
    w = _wallet(e)
    w.spend_locked, w.spend_locked_reason = True, SpendLockReason.migrating
    mtx = Transaction(
        user_id=e.user.id,
        reference="TMPM-test-0001",
        type=TransactionType.migration,
        status=TransactionStatus.processing,
        amount=Decimal("2000.00"),
        fee=Decimal("0.00"),
        meta={},
    )
    db_session.add(mtx)
    db_session.flush()
    mbook = e.money.stage_credit(
        user_id=e.user.id, tx=mtx, purpose=BookPurpose.migration, amount=Decimal("2000.00")
    )
    db_session.add(
        AnchorWalletMigration(
            user_id=e.user.id,
            amount_kobo=200_000,
            book_transfer_id=mbook.id,
            status=MigrationStatus.staged,
            created_at=datetime.now(UTC),
        )
    )
    db_session.commit()

    await _post(client, dva_charge_event(account_number=ACCT, amount_kobo=500000, event_id="fwd_5"))
    books = {b.purpose: b for b in _books(e)}
    assert set(books) == {BookPurpose.migration, BookPurpose.dva_forward}
    assert books[BookPurpose.dva_forward].transaction_id != mbook.transaction_id
    assert _wallet(e).balance == Decimal("2000.00")

    # the forward lands: mirror +5,000, the migrating lock is NOT overwritten
    assert await e.money.settle(books[BookPurpose.dva_forward].id) is SettleOutcome.completed
    w = _wallet(e)
    assert w.balance == Decimal("7000.00")
    assert w.spend_locked and w.spend_locked_reason == SpendLockReason.migrating
    # the migration still completes on its own and lifts only its lock
    assert await e.money.settle(mbook.id) is SettleOutcome.completed
    w = _wallet(e)
    assert w.balance == Decimal("7000.00") and not w.spend_locked


@pytest.mark.asyncio
async def test_over_cap_forward_lands_and_locks(db_session, client, sink):
    e = await _setup(db_session, client, provider=WalletProvider.anchor, balance="250000.00")
    w = _wallet(e)
    w.balance_cap = Decimal("300000.00")
    db_session.commit()
    await _post(
        client, dva_charge_event(account_number=ACCT, amount_kobo=10_000_000, event_id="fwd_6")
    )  # 100,000 on top of 250,000: over the 300,000 cap
    (book,) = _books(e)
    assert await e.money.settle(book.id) is SettleOutcome.completed
    w = _wallet(e)
    assert w.balance == Decimal("350000.00")  # landed money is never rejected
    assert w.spend_locked and w.spend_locked_reason == SpendLockReason.over_cap
