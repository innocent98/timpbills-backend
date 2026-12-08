"""GET /admin/anchor/nip-transfers: ids, kobo, status, age, no PII."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.db.models._enums import NipStatus, TransactionStatus, TransactionType
from app.db.models.anchor_counterparty import AnchorCounterparty
from app.db.models.anchor_nip_transfer import AnchorNipTransfer
from app.db.models.transaction import Transaction
from app.db.models.user import User

LIST = "/api/v1/admin/anchor/nip-transfers"
ACCT = "0123456789"
NAME = "ZZTESTNAME ZZSURNAME"
NARR = "zzsecretnote"


def _user(db):
    u = User(email="n1@x.com", phone="+2348030000301", full_name="Ada", password_hash="x")
    db.add(u)
    db.commit()
    return u


def _cp(db):
    cp = db.query(AnchorCounterparty).first()
    if cp is None:
        cp = AnchorCounterparty(
            bank_code="000014",
            account_number=ACCT,
            account_name=NAME,
            anchor_counterparty_id="cp-secret",
        )
        db.add(cp)
        db.commit()
    return cp


def _row(db, user, status=NipStatus.pending, *, kobo=100_000, age_s=0, reason=None):
    tx = Transaction(
        user_id=user.id,
        reference=f"TMPB{uuid4().hex[:12]}",
        type=TransactionType.bank_transfer,
        status=TransactionStatus.processing,
        amount=Decimal("1000.00"),
        meta={"account_number": ACCT, "account_name": NAME, "narration": NARR},
    )
    db.add(tx)
    db.flush()
    row = AnchorNipTransfer(
        user_id=user.id,
        transaction_id=tx.id,
        counterparty_id=_cp(db).id,
        amount_kobo=kobo,
        fee_kobo=1000,
        levy_kobo=0,
        base_reference=f"bk-{uuid4().hex[:12]}",
        status=status,
        failure_reason=reason,
        anchor_transfer_id=f"anc-secret-{uuid4().hex[:8]}" if status is not NipStatus.sending else None,
        created_at=datetime.now(UTC) - timedelta(seconds=age_s),
    )
    db.add(row)
    db.commit()
    return row


@pytest.mark.asyncio
async def test_admin_list_no_pii(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    u = _user(db)
    _row(db, u, NipStatus.pending, age_s=120)
    _row(db, u, NipStatus.failed, reason="INVALID_ACCOUNT", age_s=10)
    r = await client.get(LIST)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["total"] == 2 and data["limit"] == 20 and data["offset"] == 0
    newest = data["items"][0]
    assert newest["status"] == "failed" and newest["failure_reason"] == "INVALID_ACCOUNT"
    assert newest["amount_kobo"] == 100_000 and newest["fee_kobo"] == 1000
    assert newest["levy_kobo"] == 0
    assert {"id", "user_id", "transaction_id", "age_seconds", "created_at"} <= set(newest)
    assert data["items"][1]["age_seconds"] >= 120
    for secret in (ACCT, NAME, NARR, "anc-secret", "cp-secret"):
        assert secret not in r.text
    assert not {"account_number", "account_name", "narration", "anchor_transfer_id"} & set(newest)
    print("ADMIN_ITEM_JSON", json.dumps(newest))


@pytest.mark.asyncio
async def test_admin_list_filter_paging_and_auth(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    assert (await client.get(LIST)).status_code == 401
    await login_admin()
    u = _user(db)
    _row(db, u, NipStatus.pending, age_s=30)
    _row(db, u, NipStatus.pending, age_s=20)
    _row(db, u, NipStatus.sending, age_s=10)
    r = await client.get(LIST, params={"status": "pending"})
    assert r.json()["data"]["total"] == 2
    r = await client.get(LIST, params={"status": "sending"})
    assert r.json()["data"]["total"] == 1
    r = await client.get(LIST, params={"limit": 2, "offset": 2})
    assert len(r.json()["data"]["items"]) == 1
    r = await client.get(LIST, params={"status": "bogus"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_FILTER"
