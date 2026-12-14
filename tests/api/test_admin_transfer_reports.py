"""Admin transfer report list and resolve."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.db.models._enums import (
    MoneyRequestStatus,
    TransactionStatus,
    TransactionType,
    TransferReportReason,
    TransferReportStatus,
)
from app.db.models.money_request import MoneyRequest
from app.db.models.transaction import Transaction
from app.db.models.transfer_report import TransferReport
from tests.services.test_p2p_recipient_service import make_user

LIST = "/api/v1/admin/transfer-reports"


def _seed(db):
    a = make_user(db)
    b = make_user(db, first="Bola", last="Eze", account_name="BOLA EZE")
    for u, t, ref, other in (
        (a, TransactionType.p2p_sent, "TX-A", "TX-B"),
        (b, TransactionType.p2p_received, "TX-B", "TX-A"),
    ):
        db.add(
            Transaction(
                user_id=u.id,
                reference=ref,
                type=t,
                status=TransactionStatus.success,
                amount=Decimal("1000.00"),
                meta={"counterparty_reference": other},
            )
        )
    db.commit()
    tx = db.query(Transaction).filter_by(reference="TX-A").one()
    r1 = TransferReport(
        reporter_user_id=a.id,
        transaction_id=tx.id,
        reason=TransferReportReason.wrong_person,
        note="sent to the wrong person",
    )
    req = MoneyRequest(
        requester_id=a.id,
        payee_id=b.id,
        amount=Decimal("5.00"),
        status=MoneyRequestStatus.pending,
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    db.add_all([r1, req])
    db.commit()
    r2 = TransferReport(
        reporter_user_id=b.id,
        money_request_id=req.id,
        reason=TransferReportReason.suspicious,
        status=TransferReportStatus.resolved,
    )
    db.add(r2)
    db.commit()
    return a, b, r1, r2


@pytest.mark.asyncio
async def test_admin_endpoints_require_admin(admin_ctx):
    client, _, _ = admin_ctx
    assert (await client.get(LIST)).status_code == 401
    r = await client.post(f"{LIST}/00000000-0000-0000-0000-000000000000/resolve", json={})
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_admin_list_filters_by_status_and_hides_note_from_non_admin_routes(
    admin_ctx, login_admin
):
    client, db, _ = admin_ctx
    a, b, r1, r2 = _seed(db)
    await login_admin()
    r = await client.get(LIST)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["total"] == 2
    r = await client.get(LIST, params={"status": "open"})
    items = r.json()["data"]["items"]
    assert [i["id"] for i in items] == [str(r1.id)]
    item = items[0]
    assert item["note"] == "sent to the wrong person"
    assert item["reporter_user_id"] == str(a.id)
    assert item["counterparty_user_id"] == str(b.id)
    assert item["transaction_reference"] == "TX-A"
    assert item["reason"] == "wrong_person"
    r = await client.get(LIST, params={"status": "resolved"})
    item = r.json()["data"]["items"][0]
    assert item["money_request_id"] and item["counterparty_user_id"] == str(a.id)
    assert item["transaction_reference"] is None
    assert (await client.get(LIST, params={"status": "nope"})).status_code == 400
    # the note is not in any user facing transaction body
    from app.schemas.transaction import TransactionView

    assert "note" not in TransactionView.model_fields


@pytest.mark.asyncio
async def test_admin_resolve_sets_status_and_note(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    _, _, r1, r2 = _seed(db)
    csrf = await login_admin()
    h = {"X-CSRF-Token": csrf}
    r = await client.post(
        f"{LIST}/{r1.id}/resolve", json={"resolution_note": "Spoke to both users"}, headers=h
    )
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["status"] == "resolved" and d["resolution_note"] == "Spoke to both users"
    db.expire_all()
    row = db.get(TransferReport, r1.id)
    assert row.status is TransferReportStatus.resolved
    assert row.resolved_by is not None and row.resolved_at is not None
    again = await client.post(
        f"{LIST}/{r1.id}/resolve", json={"resolution_note": "again please"}, headers=h
    )
    assert again.status_code == 409 and again.json()["error"]["code"] == "REPORT_NOT_OPEN"
    missing = await client.post(
        f"{LIST}/00000000-0000-0000-0000-000000000000/resolve",
        json={"resolution_note": "nothing here"},
        headers=h,
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "REPORT_NOT_FOUND"


@pytest.mark.asyncio
async def test_recall_routes_require_admin(admin_ctx):
    client, _, _ = admin_ctx
    one = f"{LIST}/00000000-0000-0000-0000-000000000000"
    assert (await client.get(one)).status_code == 401
    for path in ("status", "contact-recipient", "hold", "decision"):
        assert (await client.post(f"{one}/{path}", json={})).status_code == 401


@pytest.mark.asyncio
async def test_list_keeps_its_keys_and_adds_the_recall_ones(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    _, _, r1, _r2 = _seed(db)
    await login_admin()
    item = (await client.get(LIST, params={"status": "open"})).json()["data"]["items"][0]
    assert {
        "id",
        "status",
        "reason",
        "note",
        "reporter_user_id",
        "counterparty_user_id",
        "transaction_reference",
        "money_request_id",
        "created_at",
        "resolved_at",
        "resolved_by",
        "resolution_note",
        "assigned_to",
        "sla_due_at",
        "sla_overdue",
        "first_response_at",
        "resolution_code",
        "disputed_amount",
        "hold_id",
        "case_id",
    } == set(item)
    # Seeded without a due time: never overdue.
    assert item["sla_overdue"] is False and item["sla_due_at"] is None
    for status in ("open", "investigating", "awaiting_recipient", "resolved"):
        r = await client.get(LIST, params={"status": status})
        assert r.status_code == 200, status
        assert all(i["status"] == status for i in r.json()["data"]["items"])


@pytest.mark.asyncio
async def test_detail_of_a_report_without_a_person_transfer(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    a, b, r1, r2 = _seed(db)
    await login_admin()
    data = (await client.get(f"{LIST}/{r1.id}")).json()["data"]
    assert data["transfer"]["reference"] == "TX-A"
    assert data["recall"]["reversible"] is False
    assert data["recall"]["blocked_reason"] == "not_a_person_transfer"
    assert data["recall"]["message"] and data["hold"] is None
    assert data["sender"]["id"] == str(a.id) and data["recipient"] is None
    assert data["reversal"] == {
        "state": "none",
        "reference": None,
        "amount": None,
        "failure_code": None,
        "approval_id": None,
    }
    unpaid = (await client.get(f"{LIST}/{r2.id}")).json()["data"]
    assert unpaid["recall"]["blocked_reason"] == "no_money_moved"
    assert unpaid["transfer"] is None
    assert unpaid["sender"]["id"] == str(b.id) and unpaid["recipient"]["id"] == str(a.id)
    r = await client.get(f"{LIST}/not-a-uuid")
    assert r.status_code == 404 and r.json()["error"]["code"] == "REPORT_NOT_FOUND"
