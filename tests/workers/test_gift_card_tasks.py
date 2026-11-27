"""Gift card reconcile sweep, pending-code sweep, REFUNDABLE_ON_FAILURE guard."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.sogo.errors import SogoNotFound, SogoPermanentError, SogoTemporaryError
from app.integrations.sogo.fake import FakeSogoClient
from app.integrations.sogo.schemas import SogoTransaction

PRICE = Decimal("40850.00")
FEE = Decimal("850.00")
KEY = "11111111-1111-1111-1111-111111111111"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr("app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: None)
    monkeypatch.setattr(
        "app.workers.tasks.gift_card_tasks.fetch_gift_card_codes.delay", lambda ref: None
    )


def _seed(db, *, age=timedelta(minutes=5), meta=None, status=TransactionStatus.processing):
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
    base = {
        "service_id": "gift_card",
        "brand": "Amazon",
        "product_id": 7,
        "face_amount": "25.00",
        "quantity": 1,
        "sogo_idempotency_key": KEY,
    }
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        reference=f"TMP-GC-{uuid.uuid4().hex[:8]}",
        type=TransactionType.gift_card,
        status=status,
        amount=PRICE,
        fee=FEE,
        currency="NGN",
        meta={**base, **(meta or {})},
    )
    db.add(tx)
    db.commit()
    db.query(Transaction).filter(Transaction.id == tx.id).update(
        {"created_at": datetime.now(UTC) - age}
    )
    db.commit()
    db.refresh(tx)
    return user, tx


def _refunds(db):
    db.expire_all()
    return db.query(Transaction).filter_by(type=TransactionType.refund).all()


async def _run(db, sogo):
    from app.workers.tasks.gift_card_tasks import reconcile_gift_cards_impl

    return await reconcile_gift_cards_impl(db, sogo)


class _Down(FakeSogoClient):
    """get_transaction answers 404; buy raises whatever the test sets."""

    def __init__(self, buy_exc=None, buy_result=None):
        super().__init__()
        self.buy_exc, self.buy_result = buy_exc, buy_result

    async def get_transaction(self, key):
        raise SogoNotFound("not_found")

    async def buy(self, **kw):
        self.buy_calls.append(kw)
        if self.buy_exc:
            raise self.buy_exc
        return self.buy_result


@pytest.mark.asyncio
async def test_reconcile_completed_finalises(db_session):
    _, tx = _seed(db_session, meta={"sogo_reference": "SBX1"})
    sogo = FakeSogoClient()
    sogo.set_transaction("SBX1", SogoTransaction(reference="SBX1", status="completed"))
    await _run(db_session, sogo)
    db_session.expire_all()
    assert tx.status is TransactionStatus.success
    assert tx.meta["codes_status"] == "pending"


@pytest.mark.asyncio
async def test_reconcile_processing_holds(db_session):
    _, tx = _seed(db_session, meta={"sogo_reference": "SBX1"})
    sogo = FakeSogoClient()
    sogo.set_transaction("SBX1", SogoTransaction(reference="SBX1", status="processing"))
    await _run(db_session, sogo)
    db_session.expire_all()
    assert tx.status is TransactionStatus.processing


@pytest.mark.asyncio
async def test_reconcile_failed_refunds_with_marker(db_session):
    user, tx = _seed(db_session, meta={"sogo_reference": "SBX1"})
    sogo = FakeSogoClient()
    sogo.set_transaction("SBX1", SogoTransaction(reference="SBX1", status="failed"))
    await _run(db_session, sogo)
    db_session.expire_all()
    assert tx.status is TransactionStatus.failed
    assert len(_refunds(db_session)) == 1
    assert tx.meta["refund_reference"] == _refunds(db_session)[0].reference


@pytest.mark.asyncio
async def test_reconcile_young_tx_not_picked_up(db_session):
    _, tx = _seed(db_session, age=timedelta(seconds=5), meta={"sogo_reference": "SBX1"})
    out = await _run(db_session, FakeSogoClient())
    assert out["checked"] == 0


@pytest.mark.asyncio
async def test_reconcile_404_unacknowledged_after_30min_replays_same_key(db_session):
    _, tx = _seed(db_session, age=timedelta(minutes=45))
    sogo = _Down(buy_result=SogoTransaction(reference="SBX9", status="processing"))
    await _run(db_session, sogo)
    assert len(sogo.buy_calls) == 1
    call = sogo.buy_calls[-1]
    assert call["idempotency_key"] == KEY
    assert call["product_id"] == 7
    assert call["amount"] == Decimal("25.00")
    assert call["quantity"] == 1
    assert call["expected_amount_ngn"] == Decimal("40000.00")
    db_session.expire_all()
    assert tx.meta["sogo_replay_attempts"] == 1
    assert tx.meta["sogo_last_replay_at"]


@pytest.mark.asyncio
async def test_replay_returns_transaction_holds_and_acknowledges(db_session):
    _, tx = _seed(db_session, age=timedelta(minutes=45))
    sogo = _Down(buy_result=SogoTransaction(reference="SBX9", status="processing"))
    await _run(db_session, sogo)
    db_session.expire_all()
    assert tx.status is TransactionStatus.processing
    assert tx.meta["sogo_reference"] == "SBX9"
    assert tx.meta["sogo_acknowledged"] is True
    assert _refunds(db_session) == []


@pytest.mark.asyncio
async def test_replay_definitive_error_refunds_once(db_session):
    user, tx = _seed(db_session, age=timedelta(minutes=45))
    sogo = _Down(buy_exc=SogoPermanentError("insufficient_funds", 422))
    await _run(db_session, sogo)
    await _run(db_session, sogo)
    db_session.expire_all()
    assert tx.status is TransactionStatus.failed
    assert len(_refunds(db_session)) == 1
    assert len(sogo.buy_calls) == 1  # final tx is not swept again


@pytest.mark.asyncio
async def test_replay_400_422_any_code_refunds(db_session):
    _, tx = _seed(db_session, age=timedelta(minutes=45))
    await _run(db_session, _Down(buy_exc=SogoPermanentError("weird_code", 400)))
    assert len(_refunds(db_session)) == 1


@pytest.mark.asyncio
async def test_replay_auth_error_holds(db_session):
    _, tx = _seed(db_session, age=timedelta(minutes=45))
    await _run(db_session, _Down(buy_exc=SogoPermanentError("unauthorized", 401)))
    db_session.expire_all()
    assert tx.status is TransactionStatus.processing
    assert _refunds(db_session) == []
    assert tx.meta["sogo_replay_attempts"] == 1


@pytest.mark.asyncio
async def test_replay_temporary_holds_then_ops_review_after_5(db_session):
    _, tx = _seed(db_session, age=timedelta(minutes=45))
    sogo = _Down(buy_exc=SogoTemporaryError("boom", 503))
    for _ in range(5):
        await _run(db_session, sogo)
    db_session.expire_all()
    assert tx.meta["sogo_replay_attempts"] == 5
    assert tx.meta["needs_ops_review"] is True
    assert tx.status is TransactionStatus.processing
    assert _refunds(db_session) == []
    await _run(db_session, sogo)
    assert len(sogo.buy_calls) == 5  # no sixth replay


@pytest.mark.asyncio
async def test_reconcile_404_unacknowledged_before_30min_holds(db_session):
    _, tx = _seed(db_session, age=timedelta(minutes=10))
    sogo = _Down()
    await _run(db_session, sogo)
    assert sogo.buy_calls == []
    db_session.expire_all()
    assert tx.status is TransactionStatus.processing
    assert _refunds(db_session) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ack",
    [{"sogo_reference": "SBX1"}, {"sogo_acknowledged": True}, {"sogo_status": "processing"}],
)
async def test_reconcile_404_acknowledged_never_refunds_or_replays(db_session, ack):
    """RF4: sandbox GET always 404s after a 201 or webhook."""
    _, tx = _seed(db_session, age=timedelta(hours=2), meta=ack)
    sogo = _Down(buy_exc=SogoPermanentError("insufficient_funds", 422))
    await _run(db_session, sogo)
    await _run(db_session, sogo)
    assert sogo.buy_calls == []
    db_session.expire_all()
    assert tx.status is TransactionStatus.processing
    assert _refunds(db_session) == []


@pytest.mark.asyncio
async def test_reconcile_pending_status_never_replayed(db_session):
    _, tx = _seed(db_session, age=timedelta(hours=1), status=TransactionStatus.pending)
    sogo = _Down()
    await _run(db_session, sogo)
    assert sogo.buy_calls == []


@pytest.mark.asyncio
async def test_reconcile_temporary_6h_flags_ops_no_refund(db_session):
    _, tx = _seed(db_session, age=timedelta(hours=7), meta={"sogo_reference": "SBX1"})

    class _T(FakeSogoClient):
        async def get_transaction(self, key):
            raise SogoTemporaryError("x", 503)

    await _run(db_session, _T())
    db_session.expire_all()
    assert tx.meta["needs_ops_review"] is True
    assert tx.status is TransactionStatus.processing
    assert _refunds(db_session) == []


@pytest.mark.asyncio
async def test_reconcile_kyc_cap_defers(db_session, monkeypatch):
    from app.services.wallet_service import KycCapExceeded, WalletService

    _, tx = _seed(db_session, meta={"sogo_reference": "SBX1"})
    sogo = FakeSogoClient()
    sogo.set_transaction("SBX1", SogoTransaction(reference="SBX1", status="failed"))

    def boom(self, *a, **k):
        raise KycCapExceeded("cap")

    monkeypatch.setattr(WalletService, "credit", boom)
    out = await _run(db_session, sogo)
    assert out["deferred"] == 1
    db_session.expire_all()
    assert tx.status is TransactionStatus.processing
    assert _refunds(db_session) == []


def test_gift_card_not_in_vtpass_sweep_set():
    from app.services.bill_service import REFUNDABLE_ON_FAILURE

    assert TransactionType.gift_card not in REFUNDABLE_ON_FAILURE


# ── pending codes sweep ─────────────────────────────────────────────────


class _SyncRedis:
    def set(self, *a, **k):
        return True


@pytest.mark.asyncio
async def test_pending_codes_sweep_fetches_and_stores(db_session):
    from app.workers.tasks.gift_card_tasks import fetch_pending_gift_card_codes_impl

    _, tx = _seed(
        db_session,
        status=TransactionStatus.success,
        meta={"sogo_reference": "SBX1", "codes_status": "pending"},
    )
    sogo = FakeSogoClient()
    sogo.set_transaction(
        "SBX1",
        SogoTransaction(reference="SBX1", status="completed", gift_card_codes=[{"code": "AB-1"}]),
    )
    await fetch_pending_gift_card_codes_impl(db_session, sogo, _SyncRedis())
    db_session.expire_all()
    assert tx.meta["codes_status"] == "delivered"


@pytest.mark.asyncio
async def test_pending_codes_24h_ops_review(db_session):
    from app.workers.tasks.gift_card_tasks import fetch_pending_gift_card_codes_impl

    _, tx = _seed(
        db_session,
        age=timedelta(hours=25),
        status=TransactionStatus.success,
        meta={"sogo_reference": "SBX1", "codes_status": "pending"},
    )
    sogo = FakeSogoClient()
    await fetch_pending_gift_card_codes_impl(db_session, sogo, _SyncRedis())
    db_session.expire_all()
    assert tx.meta["codes_status"] == "ops_review"
    assert tx.meta["needs_ops_review"] is True


@pytest.mark.asyncio
async def test_pending_codes_sweep_ignores_ops_review(db_session):
    from app.workers.tasks.gift_card_tasks import fetch_pending_gift_card_codes_impl

    _, tx = _seed(
        db_session,
        status=TransactionStatus.success,
        meta={"sogo_reference": "SBX1", "codes_status": "ops_review"},
    )
    out = await fetch_pending_gift_card_codes_impl(db_session, FakeSogoClient(), _SyncRedis())
    assert out["checked"] == 0


def test_beat_schedule_has_gift_card_entries():
    from app.workers.celery_app import celery_app

    beat = celery_app.conf.beat_schedule
    assert beat["reconcile-gift-cards-every-2min"]["task"].endswith("reconcile_gift_cards")
    assert beat["fetch-pending-gift-card-codes-every-2min"]["task"].endswith(
        "fetch_pending_gift_card_codes"
    )
