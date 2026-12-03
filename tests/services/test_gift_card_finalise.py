"""GiftCardFinaliser: Sogo outcomes, refunds, code storage. Money path."""

import uuid
from decimal import Decimal

import pytest
from fakeredis.aioredis import FakeRedis

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.transaction_event import TransactionEvent
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.sogo.errors import SogoNotFound
from app.integrations.sogo.fake import FakeSogoClient
from app.integrations.sogo.schemas import SogoTransaction
from app.integrations.vtpass.fake import FakeVTPassClient
from app.services.bill_service import BillService
from app.services.gift_card_service import GiftCardFinaliser
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService

PRICE = Decimal("40850.00")


@pytest.fixture
def sent(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(
        "app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: calls.append(kw)
    )
    return calls


@pytest.fixture
def enqueued(monkeypatch):
    refs: list[str] = []
    monkeypatch.setattr(
        "app.workers.tasks.gift_card_tasks.fetch_gift_card_codes.delay", refs.append
    )
    return refs


def _setup(db):
    user = User(
        id=uuid.uuid4(),
        email=f"gc-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="GC",
        password_hash="x",
        is_active=True,
    )
    db.add(user)
    db.flush()
    db.add(
        Wallet(
            id=uuid.uuid4(),
            user_id=user.id,
            balance=Decimal("1000.00"),
            balance_cap=Decimal("200000.00"),
        )
    )
    db.commit()
    txs = TransactionService(db=db)
    wallet = WalletService(db=db)
    tx = txs.create(
        user_id=user.id,
        type=TransactionType.gift_card,
        amount=PRICE,
        meta={"service_id": "gift_card", "brand": "Amazon", "sogo_reference": "SBXGC1"},
    )
    txs.transition(tx, to_status=TransactionStatus.processing, reason="wallet_debit")
    bill = BillService(
        db=db,
        tx_svc=txs,
        wallet_svc=wallet,
        provider=FakeVTPassClient(),
        redis=FakeRedis(decode_responses=True),
    )
    fin = GiftCardFinaliser(db=db, tx_service=txs, wallet=wallet, bill_service=bill)
    return user, tx, fin


def _balance(db, user):
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).one().balance


def _refunds(db):
    return db.query(Transaction).filter_by(type=TransactionType.refund).all()


def test_completed_marks_success_and_enqueues_fetch(db_session, enqueued):
    _, tx, fin = _setup(db_session)
    assert (
        fin.apply_sogo_status(tx, "COMPLETED", sogo_reference="SBXGC1", source="webhook")
        == "completed"
    )
    assert tx.status is TransactionStatus.success
    assert tx.meta["codes_status"] == "pending"
    assert tx.meta["sogo_status"] == "completed"
    assert enqueued == [tx.reference]


def test_completed_twice_is_idempotent(db_session, enqueued):
    _, tx, fin = _setup(db_session)
    fin.apply_sogo_status(tx, "completed", sogo_reference="SBXGC1", source="webhook")
    assert (
        fin.apply_sogo_status(tx, "completed", sogo_reference="SBXGC1", source="reconcile")
        == "already_processed"
    )
    events = (
        db_session.query(TransactionEvent)
        .filter_by(transaction_id=tx.id, to_status=TransactionStatus.success)
        .count()
    )
    assert events == 1
    assert len(enqueued) == 1


def test_enqueue_failure_does_not_undo_success(db_session, monkeypatch):
    _, tx, fin = _setup(db_session)

    def boom(_ref):
        raise RuntimeError("broker down")

    monkeypatch.setattr("app.workers.tasks.gift_card_tasks.fetch_gift_card_codes.delay", boom)
    assert (
        fin.apply_sogo_status(tx, "completed", sogo_reference=None, source="webhook") == "completed"
    )
    assert tx.status is TransactionStatus.success


def test_failed_then_refunded_one_refund(db_session, sent):
    user, tx, fin = _setup(db_session)
    assert fin.apply_sogo_status(tx, "failed", sogo_reference=None, source="webhook") == "refunded"
    assert tx.status is TransactionStatus.failed
    assert (
        fin.apply_sogo_status(tx, "refunded", sogo_reference=None, source="reconcile")
        == "already_processed"
    )
    assert len(_refunds(db_session)) == 1
    assert _balance(db_session, user) == Decimal("1000.00") + PRICE
    assert [c["event"].value for c in sent] == ["bill_failure_refund"]


def test_failed_without_refund_is_healed_by_later_event(db_session, sent):
    user, tx, fin = _setup(db_session)
    # Crash between the failed commit and the refund: failed, no refund row.
    fin._tx.transition(tx, to_status=TransactionStatus.failed, reason="crash")
    assert _refunds(db_session) == []
    out = fin.apply_sogo_status(tx, "failed", sogo_reference=None, source="webhook")
    assert out == "refund_healed"
    assert len(_refunds(db_session)) == 1
    assert _balance(db_session, user) == Decimal("1000.00") + PRICE


def test_already_refunded_not_refunded_again(db_session, sent):
    user, tx, fin = _setup(db_session)
    fin.apply_sogo_status(tx, "failed", sogo_reference=None, source="webhook")
    out = fin.apply_sogo_status(tx, "cancelled", sogo_reference=None, source="webhook")
    assert out == "already_processed"
    assert len(_refunds(db_session)) == 1
    assert _balance(db_session, user) == Decimal("1000.00") + PRICE


def test_find_gift_card_tx_key_then_reference(db_session):
    from app.services.gift_card_service import find_gift_card_tx

    _, tx, _ = _setup(db_session)
    tx.meta = {**tx.meta, "sogo_idempotency_key": "KEY-1"}
    db_session.commit()
    assert find_gift_card_tx(db_session, idempotency_key="KEY-1", sogo_reference=None).id == tx.id
    assert (
        find_gift_card_tx(db_session, idempotency_key="nope", sogo_reference="SBXGC1").id == tx.id
    )
    assert find_gift_card_tx(db_session, idempotency_key=None, sogo_reference="zzz") is None


def test_refunded_after_success_goes_to_ops_review(db_session, enqueued):
    user, tx, fin = _setup(db_session)
    fin.apply_sogo_status(tx, "completed", sogo_reference=None, source="webhook")
    assert (
        fin.apply_sogo_status(tx, "refunded", sogo_reference=None, source="webhook") == "ops_review"
    )
    assert tx.meta["needs_ops_review"] is True
    assert tx.status is TransactionStatus.success
    assert _refunds(db_session) == []
    assert _balance(db_session, user) == Decimal("1000.00")


def test_completed_after_refund_row_goes_to_ops_review(db_session, enqueued):
    """I1: a refund exists (e.g. manual admin) while the tx is still processing."""
    user, tx, fin = _setup(db_session)
    TransactionService(db=db_session).create_refund(
        original_tx=tx, amount=tx.amount, reason="admin_manual_refund: test"
    )
    db_session.commit()
    assert (
        fin.apply_sogo_status(tx, "completed", sogo_reference="SBXGC1", source="webhook")
        == "ops_review"
    )
    assert tx.status is TransactionStatus.processing
    assert tx.meta["needs_ops_review"] is True
    assert tx.meta.get("codes_status") is None
    assert enqueued == []


def test_processing_holds_and_stores_ack(db_session):
    _, tx, fin = _setup(db_session)
    assert (
        fin.apply_sogo_status(tx, "processing", sogo_reference="SBXGC9", source="webhook") == "held"
    )
    assert tx.status is TransactionStatus.processing
    assert tx.meta["sogo_acknowledged"] is True
    assert tx.meta["sogo_reference"] == "SBXGC1"  # first reference wins


def test_store_codes_first_write_wins_and_notifies_once(db_session, sent):
    _, tx, fin = _setup(db_session)
    assert fin.store_codes(tx, [{"code": "FIRST-1111", "pin": "1"}]) is True
    assert fin.store_codes(tx, [{"code": "SECOND-2222"}]) is True
    assert tx.meta["delivered_items"][0]["value"] == "FIRST-1111"
    assert tx.meta["codes_status"] == "delivered"
    assert len(sent) == 1
    assert sent[0]["event"].value == "gift_card_delivered"
    assert "FIRST-1111" not in str(sent[0])
    assert sent[0]["user_email"] == ""


def test_store_codes_nothing_parsable_keeps_pending(db_session, sent):
    _, tx, fin = _setup(db_session)
    tx.meta = {**tx.meta, "codes_status": "pending"}
    db_session.commit()
    assert fin.store_codes(tx, [{"nope": "x"}]) is False
    assert tx.meta["codes_status"] == "pending"
    assert "delivered_items" not in tx.meta
    assert sent == []


def test_push_copy_has_no_code():
    from app.services.notification_service import NotificationEvent, _push_copy

    copy = _push_copy(NotificationEvent.gift_card_delivered, {"brand": "Amazon"})
    assert copy.title == "Gift card ready"
    assert copy.body == "Your Amazon gift card is ready. Open the app to see it."


# ── fetch task ──────────────────────────────────────────────────────────


class _SyncRedis:
    def __init__(self):
        self.keys = set()

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys.add(key)
        return True


@pytest.mark.asyncio
async def test_fetch_task_stores_codes_and_throttles(db_session, sent):
    from app.workers.tasks.gift_card_tasks import fetch_gift_card_codes_impl

    _, tx, fin = _setup(db_session)
    tx.meta = {**tx.meta, "codes_status": "pending"}
    db_session.commit()
    sogo = FakeSogoClient()
    sogo.set_transaction(
        "SBXGC1",
        SogoTransaction(
            reference="SBXGC1", status="completed", gift_card_codes=[{"code": "ABCD-9999"}]
        ),
    )
    redis = _SyncRedis()
    assert await fetch_gift_card_codes_impl(db_session, tx.reference, sogo, redis) == "delivered"
    db_session.expire_all()
    assert tx.meta["delivered_items"][0]["value"] == "ABCD-9999"
    # codes_status is delivered now: a second call is skipped
    assert await fetch_gift_card_codes_impl(db_session, tx.reference, sogo, redis) == "skipped"


@pytest.mark.asyncio
async def test_fetch_task_not_found_leaves_pending(db_session):
    from app.workers.tasks.gift_card_tasks import fetch_gift_card_codes_impl

    _, tx, _fin = _setup(db_session)
    tx.meta = {**tx.meta, "codes_status": "pending"}
    db_session.commit()
    sogo = FakeSogoClient()  # nothing set: get_transaction raises SogoNotFound
    with pytest.raises(SogoNotFound):
        await sogo.get_transaction("SBXGC1")
    assert (
        await fetch_gift_card_codes_impl(db_session, tx.reference, sogo, _SyncRedis()) == "pending"
    )
    assert tx.meta["codes_status"] == "pending"


@pytest.mark.asyncio
async def test_fetch_task_throttled(db_session):
    from app.workers.tasks.gift_card_tasks import fetch_gift_card_codes_impl

    _, tx, _fin = _setup(db_session)
    tx.meta = {**tx.meta, "codes_status": "pending"}
    db_session.commit()
    redis = _SyncRedis()
    redis.keys.add(f"sogo:poll:{tx.reference}")
    assert (
        await fetch_gift_card_codes_impl(db_session, tx.reference, FakeSogoClient(), redis)
        == "throttled"
    )


def test_provider_result_never_finalises_gift_card(db_session, enqueued):
    from app.integrations.vtpass.schemas import BillDeliveryStatus, BillPurchaseResponse

    user, tx, fin = _setup(db_session)
    result = BillPurchaseResponse(
        request_id=tx.reference,
        transaction_id="X",
        status=BillDeliveryStatus.failed,
        code="x",
        requested_amount_ngn=PRICE,
        delivered_amount_ngn=Decimal("0.00"),
        description="",
        raw={"sogo_status": "cancelled"},
    )
    fin._bill.apply_provider_result(tx=tx, amount=PRICE, result=result)
    assert tx.status is TransactionStatus.processing
    assert tx.meta["needs_ops_review"] is True
    assert _refunds(db_session) == []
    assert _balance(db_session, user) == Decimal("1000.00")


def test_unknown_sogo_status_holds_for_ops(db_session, enqueued):
    user, tx, fin = _setup(db_session)
    out = fin.apply_sogo_status(tx, "weird", sogo_reference=None, source="webhook")
    assert out == "ops_review"
    assert tx.status is TransactionStatus.processing
    assert tx.meta["needs_ops_review"] is True
    assert _refunds(db_session) == []


# ── refund marker ───────────────────────────────────────────────────────


def test_refund_writes_marker_on_original(db_session, sent):
    _, tx, fin = _setup(db_session)
    fin.apply_sogo_status(tx, "failed", sogo_reference=None, source="webhook")
    db_session.expire_all()
    refund = _refunds(db_session)[0]
    assert tx.meta["refund_reference"] == refund.reference
    assert tx.meta["refunded_amount"] == "40850.00"


def test_heal_path_writes_marker(db_session, sent):
    _, tx, fin = _setup(db_session)
    fin._tx.transition(tx, to_status=TransactionStatus.failed, reason="crash")
    fin.apply_sogo_status(tx, "failed", sogo_reference=None, source="webhook")
    db_session.expire_all()
    refund = _refunds(db_session)[0]
    assert tx.meta["refund_reference"] == refund.reference
    assert tx.meta["refunded_amount"] == "40850.00"


# ── refund and failed status in one commit ──────────────────────────────


def test_refund_and_failed_status_commit_together(db_session, sent, monkeypatch):
    user, tx, fin = _setup(db_session)

    def boom(*_a, **_k):
        raise RuntimeError("crash before the single commit")

    monkeypatch.setattr(fin._tx, "transition", boom)
    with pytest.raises(RuntimeError):
        fin.apply_sogo_status(tx, "failed", sogo_reference=None, source="webhook")
    db_session.rollback()
    db_session.expire_all()
    assert _refunds(db_session) == []
    assert _balance(db_session, user) == Decimal("1000.00")
    assert tx.status is TransactionStatus.processing
    assert "refund_reference" not in tx.meta
    assert sent == []


def test_concurrent_duplicate_failure_event_refunds_once(db_session, sent, monkeypatch):
    """The first commit (which releases the tx lock) must already carry the
    refund row, the credit and the failed status, so a duplicate delivery that
    takes the lock next can never see failed-without-refund."""
    user, tx, fin = _setup(db_session)
    snapshots: list[tuple[int, Decimal, TransactionStatus]] = []
    real_commit = db_session.commit

    def spying_commit():
        refunds = db_session.query(Transaction).filter_by(type=TransactionType.refund).count()
        wallet = db_session.query(Wallet).filter_by(user_id=user.id).one()
        snapshots.append((refunds, wallet.balance, tx.status))
        real_commit()

    monkeypatch.setattr(db_session, "commit", spying_commit)
    fin.apply_sogo_status(tx, "failed", sogo_reference=None, source="webhook")
    assert snapshots[0] == (1, Decimal("1000.00") + PRICE, TransactionStatus.failed)
    assert len(snapshots) == 1
    assert (
        fin.apply_sogo_status(tx, "failed", sogo_reference=None, source="webhook")
        == "already_processed"
    )
    assert len(_refunds(db_session)) == 1
    assert _balance(db_session, user) == Decimal("1000.00") + PRICE


# ── Anchor wallets (refund routing) ─────────────────────────────────────


def _make_anchor(db, user):
    from app.db.models._enums import WalletProvider
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus

    w = db.query(Wallet).filter_by(user_id=user.id).one()
    w.provider = WalletProvider.anchor
    db.add(
        AnchorAccount(
            user_id=user.id,
            status=AnchorAccountStatus.active,
            deposit_account_id="dep-gc-0001",
            account_number="5500000009",
        )
    )
    db.commit()


def test_gift_card_failed_refund_stages_in_finaliser_commit(db_session, sent, monkeypatch):
    """Anchor wallet: the refund row (processing), the outbox row, the failed
    transition and the refund marker land in ONE commit; no mirror credit and no
    push yet (settle sends it)."""
    from app.db.models._enums import BookDirection, BookPurpose, BookStatus
    from app.db.models.anchor_book_transfer import AnchorBookTransfer
    from app.workers.tasks import anchor_tasks

    enq: list[str] = []
    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", enq.append)
    monkeypatch.setattr("app.core.config.settings.ANCHOR_ENABLED", True)
    user, tx, fin = _setup(db_session)
    _make_anchor(db_session, user)
    before = _balance(db_session, user)

    assert fin.apply_sogo_status(tx, "failed", sogo_reference=None, source="webhook") == "refunded"

    db_session.expire_all()
    (refund,) = _refunds(db_session)
    assert refund.status is TransactionStatus.processing
    assert tx.status is TransactionStatus.failed
    assert tx.meta["refund_reference"] == refund.reference
    assert _balance(db_session, user) == before  # nothing credited by the finaliser
    (row,) = db_session.query(AnchorBookTransfer).all()
    assert row.transaction_id == refund.id
    assert row.direction is BookDirection.credit and row.purpose is BookPurpose.refund
    assert row.status is BookStatus.queued and row.amount_kobo == 4_085_000
    assert enq == [str(row.id)]  # enqueued by the commit hook
    assert sent == []  # push comes from settle

    # a duplicate delivery stages nothing more
    assert fin.apply_sogo_status(tx, "failed", sogo_reference=None, source="reconcile") == (
        "already_processed"
    )
    assert db_session.query(AnchorBookTransfer).count() == 1


def test_gift_card_healed_refund_on_anchor_wallet_stages(db_session, sent, monkeypatch):
    from app.db.models.anchor_book_transfer import AnchorBookTransfer
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)
    user, tx, fin = _setup(db_session)
    _make_anchor(db_session, user)
    TransactionService(db=db_session).transition(
        tx, to_status=TransactionStatus.failed, reason="crash"
    )
    assert fin.apply_sogo_status(tx, "failed", sogo_reference=None, source="reconcile") == (
        "refund_healed"
    )
    assert db_session.query(AnchorBookTransfer).count() == 1
    assert sent == []
