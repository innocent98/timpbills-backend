"""POST /webhooks/anchor book.transfer.*: confirm-then-act, Master-only external credits."""

import base64
import hashlib
import hmac
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event

from app.api.deps import get_db
from app.core.config import settings
from app.core.limiter import limiter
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
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.models.wallet_credit_key import WalletCreditKey
from app.db.models.webhook_event import WebhookEvent
from app.integrations.anchor.factory import get_fake_anchor, reset_fake_anchor
from app.integrations.anchor.schemas import TransferResult
from app.main import app
from app.services import anchor_events
from app.services.anchor_money_service import AnchorMoneyService, book_reference
from app.services.transaction_service import TransactionService
from app.workers.tasks import anchor_tasks

_SECRET = "test-anchor-webhook-secret"
URL = "/api/v1/webhooks/anchor"
DEP = "dep-acct-0001"
MASTER = "master-acct-0001"
PROBE = "probe-deposit-0009"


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


@pytest.fixture(autouse=True)
def _flag_and_celery(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    sent: list[str] = []
    monkeypatch.setattr(
        anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: sent.append(rid)
    )
    return sent


@pytest.fixture
def fake():
    reset_fake_anchor()
    f = get_fake_anchor()
    f.add_org_account(MASTER, "MASTER")
    f.set_balance(MASTER, 10_000_000)
    f.set_balance(DEP, 500_000)
    f.set_balance(PROBE, 500_000)
    return f


@pytest_asyncio.fixture
async def client(db_session, monkeypatch, fake, fake_redis):
    def _get_db():
        yield db_session

    app.dependency_overrides[get_db] = _get_db
    monkeypatch.setattr(settings, "ANCHOR_WEBHOOK_SECRET", _SECRET)
    monkeypatch.setattr(settings, "ANCHOR_WEBHOOK_ALLOWED_IPS", "18.133.55.102,127.0.0.1")

    class _R:  # the handler closes its own Redis; the fixture's must survive
        def __getattr__(self, name):
            return getattr(fake_redis, name)

        async def aclose(self):
            return None

    monkeypatch.setattr(anchor_events, "_new_redis", lambda: _R())
    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    limiter.enabled = True
    app.dependency_overrides.clear()


@pytest.fixture
def notified(monkeypatch):
    calls = []
    from app.services import anchor_money_service

    monkeypatch.setattr(anchor_money_service, "dispatch_money_received", lambda r: calls.append(r))
    return calls


@pytest.fixture
def errors():
    from loguru import logger as log

    seen: list[str] = []
    hid = log.add(lambda m: seen.append(str(m)), level="ERROR")
    yield seen
    log.remove(hid)


def _user(db):
    user = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Grace Obi",
        password_hash="x",
        kyc_level=KycLevel.tier_1,
    )
    db.add(user)
    db.commit()
    db.add(
        AnchorAccount(
            user_id=user.id,
            status=AnchorAccountStatus.active,
            deposit_account_id=DEP,
            account_number="5500000001",
        )
    )
    db.add(
        Wallet(
            user_id=user.id,
            balance=Decimal("5000.00"),
            balance_cap=Decimal("300000.00"),
            provider=WalletProvider.anchor,
        )
    )
    db.commit()
    return user


def _event(transfer_id: str, etype: str, eid: str | None = None) -> dict:
    # Shape of docs/research/anchor-phase4-book-transfer-events/02-*.json
    return {
        "data": {
            "id": eid or f"ev-{uuid4().hex[:8]}",
            "type": etype,
            "attributes": {"createdAt": "2026-12-03T14:05:58.957367077", "env": "TEST"},
            "relationships": {
                "transfer": {"data": {"id": transfer_id, "type": "BOOK_TRANSFER"}},
                "destinationAccount": {"data": {"id": DEP, "type": "DepositAccount"}},
                "account": {"data": {"id": MASTER, "type": "DepositAccount"}},
            },
        },
        "included": [],
    }


def _post(client, payload: dict):
    body = json.dumps(payload).encode()
    hexd = hmac.new(_SECRET.encode(), body, hashlib.sha1).hexdigest()
    sig = {"x-anchor-signature": base64.b64encode(hexd.encode()).decode()}
    return client.post(URL, content=body, headers=sig)


def _bal(db, user):
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).one().balance


def _events(db):
    db.expire_all()
    return db.query(WebhookEvent).filter_by(provider="anchor").all()


async def _book(fake, src, dst, kobo, ref):
    return await fake.create_book_transfer(
        source_account_id=src,
        destination_account_id=dst,
        amount_kobo=kobo,
        reference=ref,
        reason="x",
    )


def _staged_credit(db, user, amount="1000.00"):
    svc = TransactionService(db=db)
    original = svc.create(user_id=user.id, type=TransactionType.airtime, amount=Decimal(amount))
    svc.transition(original, to_status=TransactionStatus.failed, reason="t")
    refund, _ = svc.create_refund(
        original_tx=original,
        amount=Decimal(amount),
        reason="t",
        status=TransactionStatus.processing,
    )
    row = AnchorMoneyService(db, None, None).stage_credit(
        user_id=user.id, tx=refund, purpose=BookPurpose.refund, amount=Decimal(amount)
    )
    db.commit()
    return refund, row.id


@pytest.mark.asyncio
async def test_book_successful_settles_matched_credit(client, db_session, fake, notified):
    user = _user(db_session)
    refund, rid = _staged_credit(db_session, user)
    # Anchor already moved it (the sender timed out): the webhook finishes the row.
    t = await _book(fake, MASTER, DEP, 100_000, f"{refund.reference.lower()}-c-a1")
    r = await _post(client, _event(t.id, "book.transfer.successful"))
    assert r.status_code == 200
    assert _bal(db_session, user) == Decimal("6000.00")
    row = db_session.get(AnchorBookTransfer, rid)
    db_session.refresh(row)
    assert row.status == BookStatus.completed and row.anchor_transfer_id == t.id
    (we,) = _events(db_session)
    assert we.processed is True


@pytest.mark.asyncio
async def test_book_successful_for_completed_row_is_noop(client, db_session, fake, notified):
    user = _user(db_session)
    refund, rid = _staged_credit(db_session, user)
    t = await _book(fake, MASTER, DEP, 100_000, f"{refund.reference.lower()}-c-a1")
    await _post(client, _event(t.id, "book.transfer.successful"))
    await _post(client, _event(t.id, "book.transfer.successful"))  # a second event
    assert _bal(db_session, user) == Decimal("6000.00")
    assert db_session.query(WalletCreditKey).filter_by(key=f"anchor_bk:{t.id}").count() == 1
    assert [e.processed for e in _events(db_session)] == [True, True]


@pytest.mark.asyncio
async def test_book_event_unmatched_master_to_user_external_credit(
    client, db_session, fake, notified
):
    user = _user(db_session)
    t = await _book(fake, MASTER, DEP, 50_000, "dashboard-sim-1")
    r = await _post(client, _event(t.id, "book.transfer.successful"))
    assert r.status_code == 200
    assert _bal(db_session, user) == Decimal("5500.00")
    tx = db_session.query(Transaction).filter_by(type=TransactionType.wallet_funding).one()
    assert tx.status == TransactionStatus.success
    assert tx.meta["funding_channel"] == "anchor_book"
    assert db_session.query(WalletCreditKey).filter_by(key=f"anchor_bk:{t.id}").count() == 1
    assert len(notified) == 1
    assert _events(db_session)[0].processed is True
    # a redelivery of the same event changes nothing
    await _post(client, _event(t.id, "book.transfer.successful", eid="ev-again"))
    assert _bal(db_session, user) == Decimal("5500.00")


@pytest.mark.asyncio
async def test_book_event_unmatched_user_source_alerts_no_money(
    client, db_session, fake, notified, errors
):
    user = _user(db_session)
    t = await _book(fake, DEP, MASTER, 50_000, "dashboard-out-1")  # user -> Master, not ours
    r = await _post(client, _event(t.id, "book.transfer.successful"))
    assert r.status_code == 200
    assert _bal(db_session, user) == Decimal("5000.00")
    assert db_session.query(Transaction).count() == 0
    assert any("anchor_book_unmatched" in e for e in errors)
    assert notified == []


@pytest.mark.asyncio
async def test_book_event_non_master_source_is_refused(client, db_session, fake, notified, errors):
    """L12 strict: a probe deposit account paying a user is never credited."""
    user = _user(db_session)
    t = await _book(fake, PROBE, DEP, 50_000, "probe-deposit-1")
    await _post(client, _event(t.id, "book.transfer.successful"))
    assert _bal(db_session, user) == Decimal("5000.00")
    assert db_session.query(WalletCreditKey).count() == 0
    assert any("anchor_book_unmatched" in e for e in errors)


@pytest.mark.asyncio
async def test_book_event_for_inactive_account_is_refused(client, db_session, fake, errors):
    user = _user(db_session)
    db_session.query(AnchorAccount).update({"status": AnchorAccountStatus.account_pending})
    db_session.commit()
    t = await _book(fake, MASTER, DEP, 50_000, "dashboard-sim-2")
    await _post(client, _event(t.id, "book.transfer.successful"))
    assert _bal(db_session, user) == Decimal("5000.00")
    assert any("anchor_book_unmatched" in e for e in errors)


@pytest.mark.asyncio
async def test_book_event_pending_stays_replayable(client, db_session, fake):
    user = _user(db_session)
    t = TransferResult(
        id="pending-1-anc_trsf",
        reference="dash-pending",
        status="PENDING",
        amount_kobo=50_000,
        kind="BOOK",
        source_account_id=MASTER,
        destination_account_id=DEP,
    )
    fake._transfers_by_id[t.id] = t
    r = await _post(client, _event(t.id, "book.transfer.successful"))
    assert r.status_code == 200
    (we,) = _events(db_session)
    assert we.processed is False and we.last_error == "not_completed" and we.attempts == 1
    assert _bal(db_session, user) == Decimal("5000.00")


@pytest.mark.asyncio
async def test_book_event_unknown_transfer_stays_replayable(client, db_session, fake):
    _user(db_session)
    await _post(client, _event("nope-anc_trsf", "book.transfer.failed"))
    (we,) = _events(db_session)
    assert we.processed is False and we.last_error == "not_found"


@pytest.mark.asyncio
async def test_book_initiated_stored_no_money(client, db_session, fake):
    user = _user(db_session)
    t = await _book(fake, MASTER, DEP, 50_000, "dashboard-sim-3")
    r = await _post(client, _event(t.id, "book.transfer.initiated"))
    assert r.status_code == 200
    assert _bal(db_session, user) == Decimal("5000.00")
    assert db_session.query(Transaction).count() == 0
    (we,) = _events(db_session)
    assert we.event_type == "book.transfer.initiated" and we.processed is False


def test_book_events_are_replayed_by_the_sweep():
    assert "book.transfer.successful" in anchor_events.ANCHOR_MONEY_EVENT_TYPES
    assert "book.transfer.failed" in anchor_events.ANCHOR_MONEY_EVENT_TYPES
    assert "book.transfer.initiated" not in anchor_events.ANCHOR_MONEY_EVENT_TYPES


@pytest.mark.asyncio
async def test_webhook_and_sweep_race_one_credit(client, db_session, fake, notified, fake_redis):
    user = _user(db_session)
    refund, rid = _staged_credit(db_session, user)
    t = await _book(fake, MASTER, DEP, 100_000, f"{refund.reference.lower()}-c-a1")

    @contextmanager
    def scope():
        yield db_session

    now = lambda: datetime.now(UTC) + timedelta(minutes=5)  # noqa: E731
    await anchor_tasks.settle_anchor_book_transfers_impl(scope, fake, fake_redis, now)
    await _post(client, _event(t.id, "book.transfer.successful"))
    await anchor_tasks.settle_anchor_book_transfers_impl(scope, fake, fake_redis, now)
    assert _bal(db_session, user) == Decimal("6000.00")
    assert db_session.query(WalletCreditKey).filter_by(key=f"anchor_bk:{t.id}").count() == 1


@pytest.mark.asyncio
async def test_book_completed_for_failed_purchase_debit_takes_late_debit_path(
    client, db_session, fake, notified
):
    """Task 3 review: COMPLETED found for a purchase debit already failed is booked
    late (mirror debit keyed, refund staged once), never reported already applied."""
    user = _user(db_session)
    svc = TransactionService(db=db_session)
    tx = svc.create(user_id=user.id, type=TransactionType.airtime, amount=Decimal("1000.00"))
    svc.transition(tx, to_status=TransactionStatus.failed, reason="anchor_debit_unconfirmed")
    row = AnchorBookTransfer(
        user_id=user.id,
        transaction_id=tx.id,
        direction=BookDirection.debit,
        purpose=BookPurpose.purchase,
        status=BookStatus.failed,
        failure_reason="not_found",
        amount_kobo=100_000,
        base_reference=book_reference(tx.reference, BookDirection.debit),
        last_attempt=1,
    )
    db_session.add(row)
    db_session.commit()
    t = await _book(fake, DEP, MASTER, 100_000, f"{row.base_reference}-a1")
    for _ in range(2):  # the second event must not debit or refund again
        await _post(client, _event(t.id, "book.transfer.successful"))
    assert _bal(db_session, user) == Decimal("4000.00")
    db_session.expire_all()
    assert db_session.get(AnchorBookTransfer, row.id).status == BookStatus.late_completed
    refunds = db_session.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).all()
    assert len(refunds) == 1 and refunds[0].amount_kobo == 100_000
    assert db_session.query(WalletCreditKey).filter_by(key=f"anchor_bk:{t.id}").count() == 1
    assert all(e.processed for e in _events(db_session))


def _failed_debit_row(db, user, kobo=100_000):
    svc = TransactionService(db=db)
    tx = svc.create(user_id=user.id, type=TransactionType.airtime, amount=Decimal(kobo) / 100)
    svc.transition(tx, to_status=TransactionStatus.failed, reason="anchor_debit_unconfirmed")
    row = AnchorBookTransfer(
        user_id=user.id,
        transaction_id=tx.id,
        direction=BookDirection.debit,
        purpose=BookPurpose.purchase,
        status=BookStatus.failed,
        failure_reason="not_found",
        amount_kobo=kobo,
        base_reference=book_reference(tx.reference, BookDirection.debit),
        last_attempt=1,
    )
    db.add(row)
    db.commit()
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["master_to_user", "wrong_amount", "other_account"])
async def test_late_debit_requires_matching_parties_and_amount(
    client, db_session, fake, notified, errors, variant
):
    user = _user(db_session)
    row = _failed_debit_row(db_session, user)
    ref = f"{row.base_reference}-a1"
    if variant == "master_to_user":
        t = await _book(fake, MASTER, DEP, 100_000, ref)
    elif variant == "wrong_amount":
        t = await _book(fake, DEP, MASTER, 99_000, ref)
    else:
        t = await _book(fake, PROBE, MASTER, 100_000, ref)
    await _post(client, _event(t.id, "book.transfer.successful"))
    assert _bal(db_session, user) == Decimal("5000.00")
    db_session.expire_all()
    assert db_session.get(AnchorBookTransfer, row.id).status == BookStatus.failed
    assert (
        db_session.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).count() == 0
    )
    assert db_session.query(WalletCreditKey).count() == 0
    assert any("anchor_book_unmatched" in e for e in errors)


@pytest.mark.asyncio
async def test_reversed_transfer_on_late_completed_row_alerts_no_money(
    client, db_session, fake, notified, errors
):
    from app.db.models._enums import BookStatus

    user = _user(db_session)
    refund, rid = _staged_credit(db_session, user)
    t = await _book(fake, MASTER, DEP, 100_000, f"{refund.reference.lower()}-c-a1")
    await _post(client, _event(t.id, "book.transfer.successful"))
    row = db_session.get(AnchorBookTransfer, rid)
    row.status = BookStatus.late_completed
    db_session.commit()
    fake._transfers_by_id[t.id] = t.model_copy(update={"status": "REVERSED"})
    await _post(client, _event(t.id, "book.transfer.failed"))
    assert _bal(db_session, user) == Decimal("6000.00")
    assert any("anchor_book_reversed" in e for e in errors)


@pytest.mark.asyncio
async def test_closed_row_with_a_different_transfer_id_alerts(client, db_session, fake, errors):
    user = _user(db_session)
    refund, rid = _staged_credit(db_session, user)
    first = await _book(fake, MASTER, DEP, 100_000, f"{refund.reference.lower()}-c-a1")
    await _post(client, _event(first.id, "book.transfer.successful"))
    assert _bal(db_session, user) == Decimal("6000.00")
    # a double send under the next attempt name
    second = await _book(fake, MASTER, DEP, 100_000, f"{refund.reference.lower()}-c-a2")
    await _post(client, _event(second.id, "book.transfer.successful"))
    assert _bal(db_session, user) == Decimal("6000.00")
    assert any("anchor_book_unmatched" in e for e in errors)


@pytest.mark.asyncio
async def test_dashboard_reference_like_comp_alice_is_an_external_credit(
    client, db_session, fake, notified
):
    from app.services.anchor_money_service import split_reference

    assert split_reference("comp-alice") == ("comp-alice", None)
    assert split_reference("abc-c-a12") == ("abc-c", 12)
    user = _user(db_session)
    refund, rid = _staged_credit(db_session, user)
    row = db_session.get(AnchorBookTransfer, rid)
    row.base_reference = "comp"  # what the old rsplit("-a") parser reduced "comp-alice" to
    db_session.commit()
    t = await _book(fake, MASTER, DEP, 50_000, "comp-alice")
    await _post(client, _event(t.id, "book.transfer.successful"))
    assert _bal(db_session, user) == Decimal("5500.00")
    assert db_session.query(Transaction).filter_by(type=TransactionType.wallet_funding).count() == 1


@pytest.mark.asyncio
async def test_reversed_transfer_on_completed_row_alerts_no_money(
    client, db_session, fake, notified, errors
):
    user = _user(db_session)
    refund, rid = _staged_credit(db_session, user)
    t = await _book(fake, MASTER, DEP, 100_000, f"{refund.reference.lower()}-c-a1")
    await _post(client, _event(t.id, "book.transfer.successful"))
    fake._transfers_by_id[t.id] = t.model_copy(update={"status": "REVERSED"})
    await _post(client, _event(t.id, "book.transfer.failed"))
    assert _bal(db_session, user) == Decimal("6000.00")
    assert any("anchor_book_reversed" in e for e in errors)
