"""Betting funding reconcile sweep (Sogo bills). Money path."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.sogo.errors import SogoNotFound, SogoTemporaryError
from app.integrations.sogo.fake import FakeSogoClient
from app.integrations.sogo.schemas import SogoTransaction

PRICE = Decimal("1000.00")
FEE = Decimal("0.00")
KEY = "11111111-1111-1111-1111-111111111111"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr("app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: None)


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
        "service_id": "betting",
        "bet_provider": "bet9ja",
        "bet_provider_label": "Bet9ja",
        "account_id": "12345678",
        "sogo_idempotency_key": KEY,
    }
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        reference=f"TMP-BET-{uuid.uuid4().hex[:8]}",
        type=TransactionType.betting_funding,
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
    from app.workers.tasks.sogo_bill_tasks import reconcile_betting_impl

    return await reconcile_betting_impl(db, sogo)


class _Lost(FakeSogoClient):
    """Sogo never saw the order: every lookup answers 404."""

    def __init__(self, fund_exc=None):
        super().__init__()
        self.fund_exc = fund_exc

    async def get_bill_transaction(self, ref_or_key, *, by_key):
        self.lookups = getattr(self, "lookups", []) + [(ref_or_key, by_key)]
        raise SogoNotFound("not_found")

    async def bet_fund(self, **kw):
        self.bet_fund_calls.append(kw)
        if self.fund_exc:
            raise self.fund_exc
        return SogoTransaction(reference="BILLREPLAY", status="processing")


@pytest.mark.asyncio
async def test_completed_finalises_without_codes(db_session):
    _, tx = _seed(db_session, meta={"sogo_reference": "BILL1"})
    sogo = FakeSogoClient()
    sogo.set_transaction("BILL1", SogoTransaction(reference="BILL1", status="completed"))
    await _run(db_session, sogo)
    db_session.expire_all()
    assert tx.status is TransactionStatus.success
    assert "codes_status" not in tx.meta


@pytest.mark.asyncio
async def test_processing_holds(db_session):
    _, tx = _seed(db_session, meta={"sogo_reference": "BILL1"})
    sogo = FakeSogoClient()
    sogo.set_transaction("BILL1", SogoTransaction(reference="BILL1", status="processing"))
    await _run(db_session, sogo)
    db_session.expire_all()
    assert tx.status is TransactionStatus.processing
    assert _refunds(db_session) == []


@pytest.mark.asyncio
async def test_stuck_processing_for_hours_alerts_ops_but_never_refunds(db_session):
    _, tx = _seed(db_session, age=timedelta(hours=7), meta={"sogo_reference": "BILL1"})
    sogo = FakeSogoClient()
    sogo.set_transaction("BILL1", SogoTransaction(reference="BILL1", status="processing"))
    out = await _run(db_session, sogo)
    db_session.expire_all()
    assert tx.status is TransactionStatus.processing
    assert tx.meta.get("needs_ops_review") is True
    assert _refunds(db_session) == []
    assert out["escalated"] >= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "refunded"])
async def test_failed_or_refunded_refunds_once(db_session, status):
    user, tx = _seed(db_session, meta={"sogo_reference": "BILL1"})
    sogo = FakeSogoClient()
    sogo.set_transaction("BILL1", SogoTransaction(reference="BILL1", status=status))
    await _run(db_session, sogo)
    await _run(db_session, sogo)
    db_session.expire_all()
    assert tx.status is TransactionStatus.failed
    assert len(_refunds(db_session)) == 1
    assert db_session.query(Wallet).filter_by(user_id=user.id).one().balance == Decimal("2000.00")


@pytest.mark.asyncio
async def test_no_reference_looks_up_by_our_key(db_session):
    _seed(db_session, age=timedelta(minutes=5))
    sogo = _Lost()
    await _run(db_session, sogo)
    assert sogo.lookups[0] == (KEY, True)


@pytest.mark.asyncio
async def test_404_young_never_refunds_or_replays(db_session):
    _, tx = _seed(db_session, age=timedelta(minutes=5))
    sogo = _Lost()
    await _run(db_session, sogo)
    db_session.expire_all()
    assert tx.status is TransactionStatus.processing
    assert _refunds(db_session) == []
    assert sogo.bet_fund_calls == []


@pytest.mark.asyncio
async def test_temporary_error_holds(db_session):
    _, tx = _seed(db_session, meta={"sogo_reference": "BILL1"})

    class _Flaky(FakeSogoClient):
        async def get_bill_transaction(self, ref_or_key, *, by_key):
            raise SogoTemporaryError(None, 503)

    await _run(db_session, _Flaky())
    db_session.expire_all()
    assert tx.status is TransactionStatus.processing
    assert _refunds(db_session) == []


@pytest.mark.asyncio
async def test_other_tx_types_untouched(db_session):
    _, tx = _seed(db_session, meta={"sogo_reference": "GC1"})
    tx.type = TransactionType.gift_card
    db_session.commit()
    sogo = FakeSogoClient()
    sogo.set_transaction("GC1", SogoTransaction(reference="GC1", status="completed"))
    await _run(db_session, sogo)
    db_session.expire_all()
    assert tx.status is TransactionStatus.processing
