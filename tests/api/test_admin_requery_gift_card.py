"""Admin requery for gift cards goes to Sogo, never VTPass, and never replays."""

import uuid
from decimal import Decimal

import pytest

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.transaction_event import TransactionEvent
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.sogo.factory import get_fake_sogo, reset_fake_sogo
from app.integrations.sogo.schemas import SogoTransaction


@pytest.fixture(autouse=True)
def _fake(monkeypatch):
    reset_fake_sogo()
    monkeypatch.setattr("app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: None)
    monkeypatch.setattr(
        "app.workers.tasks.gift_card_tasks.fetch_gift_card_codes.delay", lambda ref: None
    )
    monkeypatch.setattr(
        "app.workers.tasks.gift_card_tasks._sync_redis",
        lambda: type("R", (), {"set": lambda *a, **k: True, "close": lambda s: None})(),
    )
    yield
    reset_fake_sogo()


def _seed(db, meta=None):
    user = User(
        email=f"o-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+23480{uuid.uuid4().int % 10**8:08d}",
        full_name="Owner",
        password_hash="x",
    )
    db.add(user)
    db.flush()
    db.add(Wallet(user_id=user.id, balance=Decimal("0.00"), balance_cap=Decimal("200000.00")))
    tx = Transaction(
        user_id=user.id,
        reference=f"TMP-GC-{uuid.uuid4().hex[:8]}",
        type=TransactionType.gift_card,
        status=TransactionStatus.processing,
        amount=Decimal("40850.00"),
        fee=Decimal("850.00"),
        meta={
            "service_id": "gift_card",
            "product_id": 7,
            "face_amount": "25.00",
            "quantity": 1,
            "sogo_idempotency_key": "KEY-ADMIN-1",
            **(meta or {}),
        },
    )
    db.add(tx)
    db.commit()
    db.refresh(tx)
    return tx


async def _requery(client, csrf, tx):
    return await client.post(
        f"/api/v1/admin/transactions/{tx.reference}/requery",
        headers={"X-CSRF-Token": csrf},
    )


@pytest.mark.asyncio
async def test_requery_gift_card_completed(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    tx = _seed(db, {"sogo_reference": "SBX1"})
    get_fake_sogo().set_transaction(
        "SBX1",
        SogoTransaction(reference="SBX1", status="completed", gift_card_codes=[{"code": "AB-12"}]),
    )
    r = await _requery(client, csrf, tx)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "success"
    db.expire_all()
    fresh = db.query(Transaction).filter_by(id=tx.id).one()
    assert fresh.meta["codes_status"] == "delivered"  # fetched inline
    assert (
        db.query(TransactionEvent).filter_by(transaction_id=tx.id, reason="admin_requery").count()
        == 1
    )


@pytest.mark.asyncio
async def test_requery_gift_card_lookup_by_idempotency_key(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    tx = _seed(db)
    get_fake_sogo().set_transaction(
        "KEY-ADMIN-1", SogoTransaction(reference="SBX2", status="failed")
    )
    r = await _requery(client, csrf, tx)
    assert r.json()["data"]["status"] == "failed"
    db.expire_all()
    assert db.query(Transaction).filter_by(type=TransactionType.refund).count() == 1


@pytest.mark.asyncio
async def test_requery_gift_card_404_is_read_only(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    tx = _seed(db)  # unacknowledged, nothing known to the fake: 404
    r = await _requery(client, csrf, tx)
    assert r.status_code == 200
    assert r.json()["data"]["status"] == "processing"
    assert get_fake_sogo().buy_calls == []
    db.expire_all()
    assert db.query(Transaction).filter_by(type=TransactionType.refund).count() == 0


@pytest.mark.asyncio
async def test_requery_gift_card_refund_over_kyc_cap_is_not_500(
    admin_ctx, login_admin, monkeypatch
):
    from app.services.wallet_service import KycCapExceeded, WalletService

    client, db, _ = admin_ctx
    csrf = await login_admin()
    tx = _seed(db, {"sogo_reference": "SBX3"})
    get_fake_sogo().set_transaction("SBX3", SogoTransaction(reference="SBX3", status="failed"))

    def boom(self, *a, **k):
        raise KycCapExceeded("cap")

    monkeypatch.setattr(WalletService, "credit", boom)
    r = await _requery(client, csrf, tx)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "processing"
    db.expire_all()
    assert db.query(Transaction).filter_by(type=TransactionType.refund).count() == 0
    assert db.query(Transaction).filter_by(id=tx.id).one().status is TransactionStatus.processing
