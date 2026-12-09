"""Refund routing: Anchor wallets stage a Master -> user book transfer, Paystack
wallets keep the direct credit. Covers every site that funnels through
``credit_refund`` (bill service branches here; admin, gift card, Paystack
webhook and reconcile have their own test files)."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fakeredis.aioredis import FakeRedis

from app.core.config import settings
from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.payment import Payment
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.vtpass.fake import FakeVTPassClient
from app.integrations.vtpass.schemas import BillDeliveryStatus, BillPurchaseResponse
from app.services.anchor_money_service import AnchorMoneyService, SettleOutcome
from app.services.bill_service import BillService
from app.services.refund_router import credit_refund, credit_refund_ex
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService

DEP = "dep-acct-0001"
MASTER = "master-acct-0001"


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    from app.workers.tasks import anchor_tasks

    sent: list[str] = []
    monkeypatch.setattr(
        anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: sent.append(rid)
    )
    return sent


@pytest.fixture
def pushes(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(
        "app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: calls.append(kw)
    )
    return calls


class Env:
    pass


def _env(db, *, provider=WalletProvider.anchor, balance="4000.00") -> Env:
    e = Env()
    e.db = db
    e.user = User(
        id=uuid.uuid4(),
        email=f"r-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="Ada Obi",
        password_hash="x",
        is_active=True,
    )
    db.add(e.user)
    db.flush()
    db.add(
        Wallet(
            id=uuid.uuid4(),
            user_id=e.user.id,
            balance=Decimal(balance),
            balance_cap=Decimal("300000.00"),
            provider=provider,
        )
    )
    if provider == WalletProvider.anchor:
        db.add(
            AnchorAccount(
                user_id=e.user.id,
                status=AnchorAccountStatus.active,
                deposit_account_id=DEP,
                account_number="5500000001",
            )
        )
    db.commit()
    e.fake = FakeAnchorClient()
    e.fake.add_org_account(MASTER, "MASTER")
    e.fake.set_balance(DEP, 400_000)
    e.fake.set_balance(MASTER, 10_000_000)
    e.redis = FakeRedis(decode_responses=True)
    e.clock = {"now": datetime.now(UTC)}
    e.money = AnchorMoneyService(db, e.fake, e.redis, now=lambda: e.clock["now"])
    e.txs = TransactionService(db=db)
    e.svc = BillService(
        db=db,
        tx_svc=e.txs,
        wallet_svc=WalletService(db=db),
        provider=FakeVTPassClient(),
        redis=e.redis,
        anchor_money=e.money,
    )
    return e


def _original(e, amount="1000.00", status=TransactionStatus.processing) -> Transaction:
    tx = e.txs.create(
        user_id=e.user.id,
        type=TransactionType.airtime,
        amount=Decimal(amount),
        meta={"network": "MTN", "phone": "08012345678", "service_id": "mtn"},
    )
    e.txs.transition(tx, to_status=TransactionStatus.processing, reason="t")
    if status is TransactionStatus.failed:
        e.txs.transition(tx, to_status=TransactionStatus.failed, reason="t")
    return tx


def _mirror(e) -> Decimal:
    e.db.expire_all()
    return e.db.query(Wallet).filter_by(user_id=e.user.id).one().balance


def _refunds(e):
    e.db.expire_all()
    return e.db.query(Transaction).filter_by(user_id=e.user.id, type=TransactionType.refund).all()


def _credit_rows(e):
    e.db.expire_all()
    return e.db.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).all()


def _failed_result(tx, amount) -> BillPurchaseResponse:
    return BillPurchaseResponse(
        request_id=tx.reference,
        transaction_id="vt1",
        status=BillDeliveryStatus.failed,
        code="016",
        requested_amount_ngn=Decimal(amount),
        delivered_amount_ngn=Decimal("0.00"),
        description="failed",
        raw={},
    )


# ── routing ─────────────────────────────────────────────────────────────────


def test_anchor_wallet_stages_processing_refund_and_outbox_row(db_session):
    e = _env(db_session)
    orig = _original(e, status=TransactionStatus.failed)
    refund = credit_refund(db_session, original_tx=orig, amount=Decimal("1000.00"), reason="r")
    assert refund.status is TransactionStatus.processing
    assert _mirror(e) == Decimal("4000.00")  # no direct mirror credit
    (row,) = _credit_rows(e)
    assert row.transaction_id == refund.id
    assert row.purpose is BookPurpose.refund
    assert row.amount_kobo == 100_000
    assert row.status is BookStatus.queued


def test_paystack_wallet_credits_directly_unchanged(db_session):
    e = _env(db_session, provider=WalletProvider.paystack)
    orig = _original(e, status=TransactionStatus.failed)
    out = credit_refund_ex(db_session, original_tx=orig, amount=Decimal("1000.00"), reason="r")
    assert out.was_created and not out.deferred
    assert out.refund.status is TransactionStatus.success
    assert _mirror(e) == Decimal("5000.00")
    assert db_session.query(AnchorBookTransfer).count() == 0


def test_paystack_refund_over_cap_credits_in_full_and_locks_spend(db_session):
    """Refunded money is the user's own: a refund that lands above the KYC cap
    (wallet funded meanwhile, or tier lowered) must credit in full and lock
    outbound spend, never raise and leave the refund pending forever."""
    e = _env(db_session, provider=WalletProvider.paystack, balance="199500.00")
    orig = _original(e, amount="5000.00", status=TransactionStatus.failed)
    out = credit_refund_ex(db_session, original_tx=orig, amount=Decimal("5000.00"), reason="r")
    assert out.was_created and not out.deferred
    assert out.refund.status is TransactionStatus.success
    assert _mirror(e) == Decimal("204500.00")
    w = db_session.query(Wallet).filter_by(user_id=e.user.id).one()
    assert w.spend_locked is True
    assert w.spend_locked_reason.value == "over_cap"


@pytest.mark.asyncio
async def test_repeated_credit_refund_is_idempotent(db_session):
    """Three sequential calls on one session: one refund row, one transfer."""
    e = _env(db_session)
    orig = _original(e, status=TransactionStatus.failed)
    for reason in ("provider_failed_code_016", "vtpass.webhook", "reconcile.requery"):
        credit_refund(db_session, original_tx=orig, amount=Decimal("1000.00"), reason=reason)
    assert len(_refunds(e)) == 1
    (row,) = _credit_rows(e)
    assert await e.money.settle(row.id) is SettleOutcome.completed
    assert await e.money.settle(row.id) is SettleOutcome.already_applied
    assert len(e.fake._transfers) == 1
    assert _mirror(e) == Decimal("5000.00")  # exactly one credit
    assert db_session.query(Payment).filter_by(transaction_id=_refunds(e)[0].id).count() == 1


@pytest.mark.asyncio
async def test_refund_row_processing_until_settled(db_session):
    e = _env(db_session)
    orig = _original(e, status=TransactionStatus.failed)
    refund = credit_refund(db_session, original_tx=orig, amount=Decimal("1000.00"), reason="r")
    (row,) = _credit_rows(e)
    db_session.expire_all()
    assert db_session.get(Transaction, refund.id).status is TransactionStatus.processing
    await e.money.settle(row.id)
    db_session.expire_all()
    assert db_session.get(Transaction, refund.id).status is TransactionStatus.success
    assert _mirror(e) == Decimal("5000.00")


@pytest.mark.asyncio
async def test_refund_push_after_settle_only(db_session, pushes):
    e = _env(db_session)
    orig = _original(e)
    # the provider failed branch: refund + failed transition + (paystack) push
    e.svc.apply_provider_result(
        tx=orig, amount=Decimal("1000.00"), result=_failed_result(orig, "1000")
    )
    assert pushes == []  # nothing sent at failure time for an anchor wallet
    (row,) = _credit_rows(e)
    await e.money.settle(row.id)
    assert len(pushes) == 1
    assert pushes[0]["event"].value == "bill_failure_refund"


def test_paystack_failed_branch_still_pushes_at_failure_time(db_session, pushes):
    e = _env(db_session, provider=WalletProvider.paystack)
    orig = _original(e)
    e.svc.apply_provider_result(
        tx=orig, amount=Decimal("1000.00"), result=_failed_result(orig, "1000")
    )
    assert len(pushes) == 1
    assert _mirror(e) == Decimal("5000.00")


def test_partial_shortfall_refund_amount(db_session):
    e = _env(db_session)
    orig = _original(e, "1000.00")
    result = BillPurchaseResponse(
        request_id=orig.reference,
        transaction_id="vt1",
        status=BillDeliveryStatus.delivered,
        code="000",
        requested_amount_ngn=Decimal("1000.00"),
        delivered_amount_ngn=Decimal("700.00"),
        description="partial",
        raw={},
    )
    e.svc.apply_provider_result(tx=orig, amount=Decimal("1000.00"), result=result)
    (refund,) = _refunds(e)
    assert refund.amount == Decimal("300.00")
    (row,) = _credit_rows(e)
    assert row.amount_kobo == 30_000
    assert _mirror(e) == Decimal("4000.00")  # no bare credit on the anchor mirror


@pytest.mark.asyncio
async def test_refund_survives_master_insufficient_then_completes(db_session, caplog_errors):
    e = _env(db_session)
    e.fake.set_balance(MASTER, 0)
    orig = _original(e, status=TransactionStatus.failed)
    refund = credit_refund(db_session, original_tx=orig, amount=Decimal("1000.00"), reason="r")
    (row,) = _credit_rows(e)
    outcomes = []
    for _ in range(5):
        outcomes.append(await e.money.settle(row.id))
        e.clock["now"] += timedelta(minutes=20)
    assert all(o is SettleOutcome.rescheduled for o in outcomes)
    assert caplog_errors.text.count("anchor_book_credit_stuck") == 1
    assert _mirror(e) == Decimal("4000.00")
    db_session.expire_all()
    assert db_session.get(Transaction, refund.id).status is TransactionStatus.processing
    e.fake.set_balance(MASTER, 10_000_000)
    assert await e.money.settle(row.id) is SettleOutcome.completed
    assert _mirror(e) == Decimal("5000.00")  # one credit
    assert len(_refunds(e)) == 1 and len(_credit_rows(e)) == 1


@pytest.fixture
def caplog_errors():
    from loguru import logger as log

    class _Logs:
        text = ""

    cap = _Logs()
    hid = log.add(lambda m: setattr(cap, "text", cap.text + str(m)), level="ERROR")
    yield cap
    log.remove(hid)


@pytest.mark.asyncio
async def test_refund_race_one_transfer(db_session):
    """The three real callers (sync failure path, VTPass webhook path, and
    reconcile_pending_bills) each run in their OWN session against the same
    failed original, with both bill-service sessions holding a stale
    ``processing`` copy loaded before the reconciler refunded it."""
    from unittest.mock import patch

    from sqlalchemy.orm import sessionmaker

    from app.workers.tasks import reconcile_tasks as rt
    from tests.workers.test_reconcile_bills import _FakeRequeryProvider, _seed_bill
    from tests.workers.test_reconcile_refund_anchor import _to_anchor

    tx = _seed_bill(db_session, amount=Decimal("500.00"))
    _to_anchor(db_session, tx.user_id)
    maker = sessionmaker(bind=db_session.get_bind(), autoflush=False, future=True)
    sess_a, sess_b = maker(), maker()
    redis = FakeRedis(decode_responses=True)

    def _svc(sess):
        return BillService(
            db=sess,
            tx_svc=TransactionService(db=sess),
            wallet_svc=WalletService(db=sess),
            provider=FakeVTPassClient(),
            redis=redis,
        )

    stale_a = sess_a.get(Transaction, tx.id)
    stale_b = sess_b.get(Transaction, tx.id)
    assert stale_a.status is stale_b.status is TransactionStatus.processing

    failed = BillPurchaseResponse(
        request_id=tx.reference,
        transaction_id="vt1",
        status=BillDeliveryStatus.failed,
        code="016",
        requested_amount_ngn=Decimal("500.00"),
        delivered_amount_ngn=Decimal("0.00"),
        description="failed",
        raw={},
    )
    provider = _FakeRequeryProvider()
    provider.set_response(tx.reference, failed)

    original_close = db_session.close
    db_session.close = lambda: None
    try:
        with (
            patch.object(rt, "SessionLocal", lambda: db_session),
            patch.object(rt, "select_vtpass_client", lambda: provider),
        ):
            import asyncio

            result = await asyncio.to_thread(rt.reconcile_pending_bills)
            assert result["settled"] == 1  # reconcile refunds first
    finally:
        db_session.close = original_close
    _svc(sess_a).apply_provider_result(tx=stale_a, amount=Decimal("500.00"), result=failed)
    _svc(sess_b).apply_provider_result(tx=stale_b, amount=Decimal("500.00"), result=failed)
    sess_a.close()
    sess_b.close()

    db_session.expire_all()
    refunds = db_session.query(Transaction).filter_by(type=TransactionType.refund).all()
    assert len(refunds) == 1
    rows = db_session.query(AnchorBookTransfer).all()
    assert len(rows) == 1 and rows[0].transaction_id == refunds[0].id

    fake = FakeAnchorClient()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(MASTER, 10_000_000)
    money = AnchorMoneyService(db_session, fake, redis)
    assert await money.settle(rows[0].id) is SettleOutcome.completed
    assert await money.settle(rows[0].id) is SettleOutcome.already_applied
    assert len(fake._transfers) == 1
    db_session.expire_all()
    bal = db_session.query(Wallet).filter_by(user_id=tx.user_id).one().balance
    assert bal == Decimal("5000.00")  # 4500 + exactly one 500 credit


def _push_reason_case(db_session, pushes, reason):
    e = _env(db_session)
    orig = _original(e, status=TransactionStatus.failed)
    credit_refund(db_session, original_tx=orig, amount=Decimal("100.00"), reason=reason)
    (row,) = _credit_rows(e)
    return e, row


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason,pushes_expected",
    [
        ("provider_failed_code_016", 1),
        ("provider_permanent_failure: x", 1),
        ("partial_delivery_shortfall", 0),
        ("admin_manual_refund: because", 0),
        ("reconcile.verify.failed", 0),
    ],
)
async def test_settle_push_matches_paystack_wallet_parity(
    db_session, pushes, reason, pushes_expected
):
    e, row = _push_reason_case(db_session, pushes, reason)
    await e.money.settle(row.id)
    assert len(pushes) == pushes_expected
