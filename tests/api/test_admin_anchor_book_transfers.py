"""Admin outbox list, retry, and the in_flight_transfers user-detail field."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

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
from app.db.models.user import User
from app.db.models.wallet import Wallet

LIST = "/api/v1/admin/anchor/book-transfers"


def _user(db, n=1):
    u = User(email=f"b{n}@x.com", phone=f"+234803000020{n}", full_name="Ada", password_hash="x")
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _row(
    db,
    user,
    status=BookStatus.queued,
    *,
    direction=BookDirection.credit,
    attempts=0,
    kobo=150_000,
    age_s=0,
    counterparty=None,
    purpose=BookPurpose.refund,
):
    tx = Transaction(
        user_id=user.id,
        reference=f"ref-{uuid4().hex[:12]}",
        type=TransactionType.airtime,
        status=TransactionStatus.processing,
        amount=Decimal("100.00"),
        fee=Decimal("0.00"),
    )
    db.add(tx)
    db.flush()
    row = AnchorBookTransfer(
        user_id=user.id,
        transaction_id=tx.id,
        direction=direction,
        purpose=purpose,
        counterparty_user_id=counterparty.id if counterparty else None,
        status=status,
        amount_kobo=kobo,
        base_reference=f"bk-{uuid4().hex[:12]}",
        last_attempt=attempts,
        last_error="anchor_unavailable" if attempts else None,
        anchor_transfer_id="anc-secret-id" if status is BookStatus.completed else None,
        next_attempt_at=datetime.now(UTC) + timedelta(hours=1),
        created_at=datetime.now(UTC) - timedelta(seconds=age_s),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


@pytest.mark.asyncio
async def test_list_all_rows_and_shape(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    u = _user(db)
    _row(db, u, BookStatus.queued, attempts=3, age_s=10)
    _row(db, u, BookStatus.completed, age_s=100)
    r = await client.get(LIST)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["total"] == 2 and data["limit"] == 20 and data["offset"] == 0
    first = data["items"][0]  # newest first
    assert first["status"] == "queued"
    assert first["user_email"] == "b1@x.com"
    assert first["amount"] == "1500.00"
    assert first["attempts"] == 3
    assert first["direction"] == "credit" and first["purpose"] == "refund"
    assert first["last_error"] == "anchor_unavailable"
    assert {"id", "user_id", "transaction_id", "next_attempt_at", "created_at"} <= set(first)
    # No Anchor ids, account numbers or bodies anywhere in the payload.
    assert "anc-secret-id" not in r.text
    assert not {"anchor_transfer_id", "account_number"} & set(first)


@pytest.mark.asyncio
async def test_list_filters_and_paging(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    u = _user(db)
    _row(db, u, BookStatus.queued, attempts=1, age_s=30)
    _row(db, u, BookStatus.queued, attempts=5, age_s=20)
    _row(db, u, BookStatus.sending, attempts=7, age_s=10)
    _row(db, u, BookStatus.failed, attempts=9, age_s=5)

    r = await client.get(LIST, params={"status": "queued"})
    assert r.json()["data"]["total"] == 2
    r = await client.get(LIST, params={"min_attempts": 5})
    assert r.json()["data"]["total"] == 3
    r = await client.get(LIST, params={"status": "queued", "min_attempts": 5})
    assert [i["attempts"] for i in r.json()["data"]["items"]] == [5]
    r = await client.get(LIST, params={"limit": 2, "offset": 2})
    data = r.json()["data"]
    assert data["total"] == 4 and len(data["items"]) == 2 and data["offset"] == 2


@pytest.mark.asyncio
async def test_list_bad_status_400_and_requires_admin(admin_ctx, login_admin):
    client, _, _ = admin_ctx
    assert (await client.get(LIST)).status_code == 401
    await login_admin()
    r = await client.get(LIST, params={"status": "bogus"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID_FILTER"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [BookStatus.queued, BookStatus.sending])
async def test_retry_makes_credit_row_due_now(admin_ctx, login_admin, status):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    row = _row(db, _user(db), status)
    before = datetime.now(UTC)
    r = await client.post(f"{LIST}/{row.id}/retry", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == status.value
    db.expire_all()
    got = db.get(AnchorBookTransfer, row.id)
    nxt = got.next_attempt_at
    if nxt.tzinfo is None:
        nxt = nxt.replace(tzinfo=UTC)
    assert nxt <= datetime.now(UTC) and nxt >= before - timedelta(seconds=1)
    assert got.status is status and got.last_attempt == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,direction",
    [
        (BookStatus.completed, BookDirection.credit),
        (BookStatus.failed, BookDirection.credit),
        (BookStatus.late_completed, BookDirection.credit),
        (BookStatus.queued, BookDirection.debit),
        (BookStatus.sending, BookDirection.debit),
    ],
)
async def test_retry_not_retryable_409(admin_ctx, login_admin, status, direction):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    row = _row(db, _user(db), status, direction=direction)
    stamp = row.next_attempt_at
    r = await client.post(f"{LIST}/{row.id}/retry", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "BOOK_TRANSFER_NOT_RETRYABLE"
    db.expire_all()
    assert db.get(AnchorBookTransfer, row.id).next_attempt_at == stamp


@pytest.mark.asyncio
async def test_retry_unknown_404(admin_ctx, login_admin):
    client, _, _ = admin_ctx
    csrf = await login_admin()
    h = {"X-CSRF-Token": csrf}
    r = await client.post(f"{LIST}/not-a-uuid/retry", headers=h)
    assert r.status_code == 404
    r = await client.post(f"{LIST}/{uuid4()}/retry", headers=h)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "BOOK_TRANSFER_NOT_FOUND"


@pytest.mark.asyncio
async def test_retry_requires_admin_and_csrf(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    row = _row(db, _user(db))
    r = await client.post(f"{LIST}/{row.id}/retry")
    assert r.status_code == 401
    await login_admin()
    r = await client.post(f"{LIST}/{row.id}/retry")
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_user_detail_in_flight_transfers_count(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    u = _user(db)
    db.add(AnchorAccount(user_id=u.id, status=AnchorAccountStatus.active))
    db.add(Wallet(user_id=u.id, provider=WalletProvider.anchor))
    db.commit()
    other = _user(db, 2)
    _row(db, u, BookStatus.queued)
    _row(db, u, BookStatus.sending, direction=BookDirection.debit)
    _row(db, u, BookStatus.completed)
    _row(db, u, BookStatus.failed)
    _row(db, other, BookStatus.queued)
    block = (await client.get(f"/api/v1/admin/users/{u.id}")).json()["data"]["anchor"]
    assert block["in_flight_transfers"] == 2


def _p2p_row(db, sender, recipient, status=BookStatus.sending):
    return _row(
        db,
        sender,
        status,
        direction=BookDirection.transfer,
        purpose=BookPurpose.p2p,
        counterparty=recipient,
    )


@pytest.mark.asyncio
async def test_admin_list_shows_transfer_rows_without_pii(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    sender, recipient = _user(db), _user(db, 2)
    recipient.full_name = "Bola Recipient Secret"
    recipient.phone = "+2348099999999"
    db.commit()
    row = _p2p_row(db, sender, recipient)
    r = await client.get(LIST)
    assert r.status_code == 200, r.text
    (item,) = r.json()["data"]["items"]
    assert item["direction"] == "transfer" and item["purpose"] == "p2p"
    assert item["id"] == str(row.id)
    assert item["user_id"] == str(sender.id)
    assert item["counterparty_user_id"] == str(recipient.id)
    assert "Secret" not in r.text and "+2348099999999" not in r.text
    assert "b2@x.com" not in r.text and "narration" not in item


@pytest.mark.asyncio
async def test_admin_retry_transfer_row_409(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    row = _p2p_row(db, _user(db), _user(db, 2))
    stamp = row.next_attempt_at
    r = await client.post(f"{LIST}/{row.id}/retry", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "BOOK_TRANSFER_NOT_RETRYABLE"
    db.expire_all()
    assert db.get(AnchorBookTransfer, row.id).next_attempt_at == stamp


@pytest.mark.asyncio
async def test_user_detail_in_flight_counts_both_p2p_roles(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    a, b = _user(db), _user(db, 2)
    for u in (a, b):
        db.add(AnchorAccount(user_id=u.id, status=AnchorAccountStatus.active))
        db.add(Wallet(user_id=u.id, provider=WalletProvider.anchor))
    db.commit()
    _p2p_row(db, a, b)
    _p2p_row(db, a, b, status=BookStatus.completed)
    for u in (a, b):
        block = (await client.get(f"/api/v1/admin/users/{u.id}")).json()["data"]["anchor"]
        assert block["in_flight_transfers"] == 1
