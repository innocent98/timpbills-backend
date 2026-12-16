"""Admin requery for betting funding goes to Sogo bills, never VTPass, never replays."""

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
        reference=f"TMP-BET-{uuid.uuid4().hex[:8]}",
        type=TransactionType.betting_funding,
        status=TransactionStatus.processing,
        amount=Decimal("1000.00"),
        fee=Decimal("0.00"),
        meta={
            "service_id": "betting",
            "bet_provider": "bet9ja",
            "account_id": "12345678",
            "sogo_idempotency_key": "KEY-ADMIN-B1",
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
async def test_requery_betting_completed(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    tx = _seed(db, {"sogo_reference": "BILL1"})
    get_fake_sogo().set_transaction("BILL1", SogoTransaction(reference="BILL1", status="completed"))
    r = await _requery(client, csrf, tx)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "success"
    db.expire_all()
    fresh = db.query(Transaction).filter_by(id=tx.id).one()
    assert "codes_status" not in fresh.meta
    assert (
        db.query(TransactionEvent).filter_by(transaction_id=tx.id, reason="admin_requery").count()
        == 1
    )


@pytest.mark.asyncio
async def test_requery_betting_by_key_failed_refunds(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    tx = _seed(db)
    get_fake_sogo().set_transaction(
        "KEY-ADMIN-B1", SogoTransaction(reference="BILL2", status="failed")
    )
    r = await _requery(client, csrf, tx)
    assert r.json()["data"]["status"] == "failed"
    db.expire_all()
    assert db.query(Transaction).filter_by(type=TransactionType.refund).count() == 1


@pytest.mark.asyncio
async def test_requery_betting_404_is_read_only(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    tx = _seed(db)
    r = await _requery(client, csrf, tx)
    assert r.status_code == 200
    assert r.json()["data"]["status"] == "processing"
    assert get_fake_sogo().bet_fund_calls == []
    db.expire_all()
    assert db.query(Transaction).filter_by(type=TransactionType.refund).count() == 0
