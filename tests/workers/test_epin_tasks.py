"""ePIN: pack fetch, pack sweep and reconcile sweep (Sogo bills). Money path."""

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
from app.integrations.sogo.fake import TINY_WEBP, TINY_WEBP_DATA_URI
from app.integrations.sogo.schemas import SogoTransaction
from app.db.models.epin_pack import EpinPack

PRICE = Decimal("10000.00")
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
        "service_id": "epin",
        "network": "9mobile",
        "network_name": "9mobile",
        "denomination": 500,
        "quantity": 2,
        "sogo_idempotency_key": KEY,
    }
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        reference=f"TMP-EP-{uuid.uuid4().hex[:8]}",
        type=TransactionType.epin,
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


def _cards(n=2):
    return [
        {"id": f"P{i}", "network": "t2mobile", "denomination": 500, "image_url": TINY_WEBP_DATA_URI}
        for i in range(n)
    ]


class _Redis:
    def __init__(self, ok=True):
        self.ok = ok

    def set(self, *a, **k):
        return self.ok


def _done(db, tx, **meta):
    tx.status = TransactionStatus.success
    tx.meta = {**tx.meta, "sogo_reference": "BILLEP1", "packs_status": "pending", **meta}
    db.commit()


async def _fetch(db, ref, sogo, redis=None):
    from app.workers.tasks.sogo_bill_tasks import fetch_epin_packs_impl

    return await fetch_epin_packs_impl(db, ref, sogo, redis or _Redis())


def _sogo_with(cards, status="completed"):
    s = FakeSogoClient()
    s.set_transaction(
        "BILLEP1", SogoTransaction(reference="BILLEP1", status=status, epin_cards=cards)
    )
    return s


def _packs(db):
    db.expire_all()
    return db.query(EpinPack).order_by(EpinPack.idx).all()


@pytest.mark.asyncio
async def test_fetch_seals_every_pack_and_delivers(db_session, monkeypatch):
    sent = []
    monkeypatch.setattr(
        "app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: sent.append(kw)
    )
    _, tx = _seed(db_session)
    _done(db_session, tx)
    assert await _fetch(db_session, tx.reference, _sogo_with(_cards())) == "delivered"
    db_session.expire_all()
    assert tx.meta["packs_status"] == "delivered" and tx.meta["pack_count"] == 2
    packs = _packs(db_session)
    assert [(p.idx, p.network, p.denomination, p.content_type) for p in packs] == [
        (0, "9mobile", 500, "image/webp"),
        (1, "9mobile", 500, "image/webp"),
    ]
    assert all(TINY_WEBP not in p.ciphertext or p.ciphertext.startswith(b"plain|") for p in packs)
    assert [s["event"].value for s in sent] == ["epin_ready"]
    assert "base64" not in str(tx.meta)


@pytest.mark.asyncio
async def test_fetch_is_idempotent(db_session):
    _, tx = _seed(db_session)
    _done(db_session, tx)
    sogo = _sogo_with(_cards())
    await _fetch(db_session, tx.reference, sogo)
    assert await _fetch(db_session, tx.reference, sogo) == "skipped"
    assert len(_packs(db_session)) == 2


@pytest.mark.asyncio
async def test_fetch_partial_images_keep_pending_then_complete(db_session):
    _, tx = _seed(db_session)
    _done(db_session, tx)
    sogo = _sogo_with(_cards())
    calls = {"n": 0}
    real = sogo.epin_image

    async def flaky(card):
        calls["n"] += 1
        if card["id"] == "P1" and calls["n"] <= 2:
            raise SogoTemporaryError(None, 503)
        return await real(card)

    sogo.epin_image = flaky
    assert await _fetch(db_session, tx.reference, sogo) == "pending"
    db_session.expire_all()
    assert tx.meta["packs_status"] == "pending" and len(_packs(db_session)) == 1
    assert await _fetch(db_session, tx.reference, sogo) == "delivered"
    assert [p.idx for p in _packs(db_session)] == [0, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["processing", "no_cards", "not_found", "temporary"])
async def test_fetch_holds_when_sogo_is_not_ready(db_session, variant):
    _, tx = _seed(db_session)
    _done(db_session, tx)
    if variant == "processing":
        sogo = _sogo_with(_cards(), status="processing")
    elif variant == "no_cards":
        sogo = _sogo_with([])
    elif variant == "not_found":
        sogo = FakeSogoClient()
    else:
        sogo = FakeSogoClient()

        async def boom(*a, **k):
            raise SogoTemporaryError(None, 503)

        sogo.get_bill_transaction = boom
    assert await _fetch(db_session, tx.reference, sogo) == "pending"
    assert _packs(db_session) == []


@pytest.mark.asyncio
async def test_fetch_skips_unfinished_or_other_orders(db_session):
    _, tx = _seed(db_session, meta={"sogo_reference": "BILLEP1", "packs_status": "pending"})
    assert (
        await _fetch(db_session, tx.reference, _sogo_with(_cards())) == "skipped"
    )  # not success yet
    assert await _fetch(db_session, "nope", FakeSogoClient()) == "skipped"


@pytest.mark.asyncio
async def test_fetch_throttled(db_session):
    _, tx = _seed(db_session)
    _done(db_session, tx)
    out = await _fetch(db_session, tx.reference, _sogo_with(_cards()), _Redis(ok=False))
    assert out == "throttled" and _packs(db_session) == []


@pytest.mark.asyncio
async def test_pack_sweep_gives_up_after_24h_for_ops(db_session):
    from app.workers.tasks.sogo_bill_tasks import fetch_pending_epin_packs_impl

    _, old = _seed(db_session, age=timedelta(hours=25))
    _done(db_session, old)
    _, young = _seed(db_session, age=timedelta(minutes=10))
    _done(db_session, young)
    out = await fetch_pending_epin_packs_impl(db_session, _sogo_with(_cards()), _Redis())
    db_session.expire_all()
    assert out["ops_review"] == 1 and old.meta["packs_status"] == "ops_review"
    assert old.meta["needs_ops_review"] is True
    assert old.status is TransactionStatus.success and _refunds(db_session) == []
    assert young.meta["packs_status"] == "delivered"


# ── reconcile sweep ────────────────────────────────────────────────────


async def _run(db, sogo):
    from app.workers.tasks.sogo_bill_tasks import reconcile_epin_impl

    return await reconcile_epin_impl(db, sogo)


@pytest.mark.asyncio
async def test_reconcile_completed_queues_pack_fetch(db_session, monkeypatch):
    refs = []
    monkeypatch.setattr("app.workers.tasks.sogo_bill_tasks.fetch_epin_packs.delay", refs.append)
    _, tx = _seed(db_session, meta={"sogo_reference": "BILLEP1"})
    sogo = FakeSogoClient()
    sogo.set_transaction("BILLEP1", SogoTransaction(reference="BILLEP1", status="completed"))
    await _run(db_session, sogo)
    db_session.expire_all()
    assert tx.status is TransactionStatus.success and tx.meta["packs_status"] == "pending"
    assert refs == [tx.reference]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "refunded"])
async def test_reconcile_failed_refunds_once(db_session, status):
    user, tx = _seed(db_session, meta={"sogo_reference": "BILLEP1"})
    sogo = FakeSogoClient()
    sogo.set_transaction("BILLEP1", SogoTransaction(reference="BILLEP1", status=status))
    await _run(db_session, sogo)
    await _run(db_session, sogo)
    db_session.expire_all()
    assert tx.status is TransactionStatus.failed and len(_refunds(db_session)) == 1
    assert db_session.query(Wallet).filter_by(user_id=user.id).one().balance == Decimal("11000.00")


@pytest.mark.asyncio
async def test_reconcile_refund_after_success_goes_to_ops(db_session, monkeypatch):
    monkeypatch.setattr("app.workers.tasks.sogo_bill_tasks.fetch_epin_packs.delay", lambda r: None)
    _, tx = _seed(db_session, meta={"sogo_reference": "BILLEP1"})
    sogo = FakeSogoClient()
    sogo.set_transaction("BILLEP1", SogoTransaction(reference="BILLEP1", status="completed"))
    await _run(db_session, sogo)
    sogo.set_transaction("BILLEP1", SogoTransaction(reference="BILLEP1", status="refunded"))
    await _run(db_session, sogo)
    db_session.expire_all()
    assert tx.status is TransactionStatus.success and _refunds(db_session) == []


@pytest.mark.asyncio
async def test_reconcile_replay_after_a_lost_order_uses_sogo_network_code(db_session):
    class Lost(FakeSogoClient):
        async def get_bill_transaction(self, ref_or_key, *, by_key):
            raise SogoNotFound("not_found")

    _, tx = _seed(db_session, age=timedelta(minutes=45))  # unacknowledged, past 30 min
    sogo = Lost()
    await _run(db_session, sogo)
    (call,) = sogo.epin_buy_calls
    assert call["network"] == "t2mobile" and call["denomination"] == 500 and call["quantity"] == 2
    assert call["idempotency_key"] == KEY
    assert _refunds(db_session) == []


@pytest.mark.asyncio
async def test_reconcile_young_404_never_replays_or_refunds(db_session):
    class Lost(FakeSogoClient):
        async def get_bill_transaction(self, ref_or_key, *, by_key):
            raise SogoNotFound("not_found")

    _, tx = _seed(db_session, age=timedelta(minutes=5))
    sogo = Lost()
    await _run(db_session, sogo)
    assert sogo.epin_buy_calls == [] and _refunds(db_session) == []
    db_session.expire_all()
    assert tx.status is TransactionStatus.processing


@pytest.mark.asyncio
async def test_betting_sweep_ignores_epin_orders(db_session):
    from app.workers.tasks.sogo_bill_tasks import reconcile_betting_impl

    _, tx = _seed(db_session, meta={"sogo_reference": "BILLEP1"})
    sogo = FakeSogoClient()
    sogo.set_transaction("BILLEP1", SogoTransaction(reference="BILLEP1", status="completed"))
    await reconcile_betting_impl(db_session, sogo)
    db_session.expire_all()
    assert tx.status is TransactionStatus.processing


@pytest.mark.asyncio
async def test_pack_identity_is_the_sogo_id_not_list_position(db_session):
    """The buy response listed P0 and P1; the later lookup lists them reordered
    plus a duplicate: each pack is stored once and the order is complete."""
    _, tx = _seed(db_session)
    _done(db_session, tx)
    from app.services.epin_service import EpinPackStore

    store = EpinPackStore(db_session)
    c = _cards(2)
    assert store.store_pack(tx, c[1], 0, "image/webp", TINY_WEBP) is True  # P1 first
    assert store.store_pack(tx, c[1], 0, "image/webp", TINY_WEBP) is False  # same pack again
    db_session.commit()
    assert await _fetch(db_session, tx.reference, _sogo_with(list(reversed(c)))) == "delivered"
    packs = _packs(db_session)
    assert sorted(p.sogo_pack_id for p in packs) == ["P0", "P1"]
    assert [p.idx for p in packs] == [0, 1]


@pytest.mark.asyncio
async def test_two_packs_without_ids_are_not_collapsed(db_session):
    _, tx = _seed(db_session)
    _done(db_session, tx)
    cards = [{"network": "t2mobile", "denomination": 500, "image_url": TINY_WEBP_DATA_URI}] * 2
    assert await _fetch(db_session, tx.reference, _sogo_with(cards)) == "delivered"
    assert len(_packs(db_session)) == 2


@pytest.mark.asyncio
async def test_storing_the_same_pack_twice_is_a_no_op(db_session):
    from app.services.epin_service import EpinPackStore

    _, tx = _seed(db_session)
    _done(db_session, tx)
    store = EpinPackStore(db_session)
    c = _cards(1)[0]
    assert store.store_pack(tx, c, 0, "image/webp", TINY_WEBP) is True
    db_session.commit()
    assert store.store_pack(tx, c, 0, "image/webp", TINY_WEBP) is False
    assert len(_packs(db_session)) == 1
