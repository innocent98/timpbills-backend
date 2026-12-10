"""Admin holds, flags, notes and the timeline over HTTP (AML plan Task 6b)."""

import uuid
from decimal import Decimal

import pytest

from app.api.v1.endpoints import admin_holds
from app.db.models._enums import TransactionType
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole
from app.db.models.transaction_hold import TransactionHold
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.services import transaction_gate as gate_mod
from app.services.transaction_gate import TransactionGate
from app.services.transaction_service import TransactionService

API = "/api/v1/admin"
CP = "user:00000000-0000-0000-0000-0000000000bb"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    sent: list[tuple] = []
    monkeypatch.setattr(gate_mod, "_alert", lambda *a, **k: None)
    monkeypatch.setattr(gate_mod, "_notify_user", lambda *a, **k: None)
    monkeypatch.setattr(admin_holds, "notify_user", lambda db, uid, ev: sent.append((uid, ev)))
    return sent


def _user(db, balance="5000.00"):
    u = User(email=f"c{uuid.uuid4().hex[:6]}@x.com", phone=f"+23480{uuid.uuid4().int % 10**8:08d}",
             full_name="Customer Person", password_hash="x", kyc_level=KycLevel.tier_2)
    db.add(u)
    db.commit()
    db.add(Wallet(user_id=u.id, balance=Decimal(balance), balance_cap=Decimal("500000.00")))
    db.commit()
    return u


def _h(csrf):
    return {"X-CSRF-Token": csrf}


async def _review_and_hold(client, db, csrf, user, amount="1000.00"):
    r = await client.post(f"{API}/holds", json={
        "user_id": str(user.id), "reason_code": "fraud_suspected", "note": "pattern"},
        headers=_h(csrf))
    assert r.status_code == 201, r.text
    d = TransactionGate(db).check(user_id=user.id, rail="p2p", amount=Decimal(amount),
                                  counterparty_key=CP)
    assert d.outcome == "hold"
    return r.json()["data"], d.hold_reference


@pytest.mark.asyncio
async def test_review_hold_queue_release_and_audit(admin_ctx, login_admin, _quiet):
    client, db, _ = admin_ctx
    csrf = await login_admin(role=AdminRole.compliance)
    user = _user(db)
    review, ref = await _review_and_hold(client, db, csrf, user)
    assert review["status"] == "active" and review["min_amount"] == "0.00"

    r = await client.get(f"{API}/holds?kind=payment&status=pending")
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["pending_payment_holds"] == 1
    [item] = data["items"]
    assert item["reference"] == ref and item["kind"] == "payment"
    assert item["counterparty_key"] == CP and item["created_at"].endswith("+00:00")

    r = await client.post(f"{API}/holds/{ref}/release",
                          json={"reason": "customer confirmed", "notify": True}, headers=_h(csrf))
    assert r.status_code == 200, r.text
    body = r.json()["data"]
    assert body["status"] == "released" and body["release_state"] == "open"
    assert body["release_expires_at"].endswith("+00:00")
    assert _quiet == [(user.id, "transfer_released")]

    r = await client.post(f"{API}/holds/{ref}/block", json={"reason": "late"}, headers=_h(csrf))
    assert r.status_code == 409 and r.json()["error"]["code"] == "HOLD_NOT_PENDING"

    actions = [a for (a,) in db.query(AdminAuditLog.action).order_by(AdminAuditLog.id)]
    assert "payment.review.place" in actions and "payment.release" in actions


@pytest.mark.asyncio
async def test_block_and_end_review(admin_ctx, login_admin, _quiet):
    client, db, _ = admin_ctx
    csrf = await login_admin(role=AdminRole.compliance)
    user = _user(db)
    review, ref = await _review_and_hold(client, db, csrf, user)
    r = await client.post(f"{API}/holds/{ref}/block",
                          json={"reason": "mule pattern", "notify": False}, headers=_h(csrf))
    assert r.status_code == 200 and r.json()["data"]["status"] == "blocked"
    assert _quiet == []  # notify off: nothing sent
    r = await client.post(f"{API}/holds", json={
        "user_id": str(user.id), "reason_code": "fraud_suspected"}, headers=_h(csrf))
    assert r.status_code == 409 and r.json()["error"]["code"] == "REVIEW_ALREADY_ACTIVE"
    r = await client.post(f"{API}/payment-reviews/{review['id']}/end",
                          json={"reason": "cleared"}, headers=_h(csrf))
    assert r.status_code == 200 and r.json()["data"]["status"] == "ended"
    r = await client.get(f"{API}/payment-reviews?user_id={user.id}")
    assert r.json()["data"]["items"][0]["status"] == "ended"


@pytest.mark.asyncio
async def test_hold_validation_errors(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(role=AdminRole.compliance)
    user = _user(db)
    r = await client.post(f"{API}/holds", json={"user_id": str(user.id), "reason_code": "nope"},
                          headers=_h(csrf))
    assert r.status_code == 422 and r.json()["error"]["code"] == "HOLD_REASON_INVALID"
    r = await client.post(f"{API}/holds/HLDNOPE/release", json={"reason": "abc"}, headers=_h(csrf))
    assert r.status_code == 404 and r.json()["error"]["code"] == "HOLD_NOT_FOUND"
    r = await client.get(f"{API}/holds?status=bogus&kind=payment")
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_FILTER"


@pytest.mark.asyncio
async def test_wallet_hold_place_list_release(admin_ctx, login_admin, _quiet):
    client, db, _ = admin_ctx
    csrf = await login_admin(role=AdminRole.compliance)
    user = _user(db)
    r = await client.post(f"{API}/wallet-holds", json={
        "user_id": str(user.id), "amount": "6000.00", "reason_code": "transfer_recall",
        "note": "disputed"}, headers=_h(csrf))
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "HOLD_EXCEEDS_BALANCE"
    assert r.json()["error"]["details"] == {"holdable": "5000.00"}
    r = await client.post(f"{API}/wallet-holds", json={
        "user_id": str(user.id), "amount": "1500.00", "reason_code": "transfer_recall",
        "note": "disputed"}, headers=_h(csrf))
    assert r.status_code == 201, r.text
    hold = r.json()["data"]
    assert hold["status"] == "active" and hold["amount"] == "1500.00"
    assert _quiet == [(user.id, "funds_on_hold")]
    r = await client.get(f"{API}/wallet-holds?user_id={user.id}")
    assert r.json()["data"]["active_total"] == "1500.00"
    r = await client.request("DELETE", f"{API}/wallet-holds/{hold['id']}",
                             json={"reason": "resolved"}, headers=_h(csrf))
    assert r.status_code == 200 and r.json()["data"]["status"] == "released"
    assert _quiet[-1] == (user.id, "funds_hold_released")


@pytest.mark.asyncio
async def test_wallet_hold_refused_while_a_payment_is_in_flight(admin_ctx, login_admin):
    client, db, redis = admin_ctx
    csrf = await login_admin(role=AdminRole.compliance)
    user = _user(db)
    await redis.set(f"anchor:money:{user.id}", "someone", ex=30)
    r = await client.post(f"{API}/wallet-holds", json={
        "user_id": str(user.id), "amount": "10.00", "reason_code": "transfer_recall",
        "note": "x y z"}, headers=_h(csrf))
    assert r.status_code == 409 and r.json()["error"]["code"] == "PAYMENT_IN_PROGRESS"


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [AdminRole.support, AdminRole.finance])
async def test_support_and_finance_cannot_hold(admin_ctx, login_admin, role):
    client, db, _ = admin_ctx
    csrf = await login_admin(role=role)
    user = _user(db)
    for method, path, body in (
        ("GET", f"{API}/holds", None),
        ("POST", f"{API}/holds", {"user_id": str(user.id), "reason_code": "other"}),
        ("POST", f"{API}/wallet-holds", {"user_id": str(user.id), "amount": "1",
                                         "reason_code": "other"}),
        ("GET", f"{API}/users/{user.id}/timeline", None) if role == AdminRole.finance else
        ("GET", f"{API}/wallet-holds", None),
    ):
        r = await client.request(method, path, json=body, headers=_h(csrf))
        assert r.status_code == 403, (path, r.text)
        assert r.json()["error"]["code"] == "ADMIN_FORBIDDEN"


@pytest.mark.asyncio
async def test_flag_filter_and_detail(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(role=AdminRole.compliance)
    user = _user(db)
    tx = TransactionService(db=db).create(user_id=user.id, type=TransactionType.airtime,
                                          amount=Decimal("100.00"), meta={})
    TransactionService(db=db).create(user_id=user.id, type=TransactionType.airtime,
                                     amount=Decimal("200.00"), meta={})
    r = await client.post(f"{API}/transactions/{tx.reference}/flag",
                          json={"flag_type": "suspicious", "reason": "odd timing"},
                          headers=_h(csrf))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["flags"][0]["flag_type"] == "suspicious"
    r = await client.post(f"{API}/transactions/{tx.reference}/flag",
                          json={"flag_type": "suspicious", "reason": "again"}, headers=_h(csrf))
    assert r.status_code == 409 and r.json()["error"]["code"] == "FLAG_ALREADY_ACTIVE"

    r = await client.get(f"{API}/transactions?flagged=true")
    items = r.json()["data"]["items"]
    assert [i["reference"] for i in items] == [tx.reference] and items[0]["flagged"] is True
    r = await client.get(f"{API}/transactions?flagged=false")
    assert all(i["flagged"] is False for i in r.json()["data"]["items"])
    r = await client.get(f"{API}/transactions/{tx.reference}")
    assert r.json()["data"]["flags"][0]["reason"] == "odd timing"

    r = await client.post(f"{API}/transactions/{tx.reference}/flag",
                          json={"flag_type": "suspicious", "reason": "explained", "clear": True},
                          headers=_h(csrf))
    assert r.status_code == 200 and r.json()["data"]["flags"][0]["cleared_at"] is not None
    r = await client.get(f"{API}/transactions?flagged=true")
    assert r.json()["data"]["items"] == []


@pytest.mark.asyncio
async def test_notes_follow_the_target_permission(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    user = _user(db)
    tx = TransactionService(db=db).create(user_id=user.id, type=TransactionType.airtime,
                                          amount=Decimal("100.00"), meta={})
    csrf = await login_admin(email="fin@x.com", role=AdminRole.finance)
    r = await client.post(f"{API}/notes", json={"target_type": "transaction",
                                                "target_id": tx.reference, "body": "refund ok"},
                          headers=_h(csrf))
    assert r.status_code == 201, r.text
    r = await client.post(f"{API}/notes", json={"target_type": "user",
                                                "target_id": str(user.id), "body": "x"},
                          headers=_h(csrf))
    assert r.status_code == 403
    assert r.json()["error"]["details"] == {"permission": "users.view"}
    r = await client.post(f"{API}/notes", json={"target_type": "transaction",
                                                "target_id": "NOPE", "body": "x"},
                          headers=_h(csrf))
    assert r.status_code == 404 and r.json()["error"]["code"] == "TARGET_NOT_FOUND"
    r = await client.get(f"{API}/notes?target_type=transaction&target_id={tx.reference}")
    assert [n["body"] for n in r.json()["data"]["items"]] == ["refund ok"]


@pytest.mark.asyncio
async def test_timeline_merges_and_hides_holds_from_support(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    user = _user(db)
    csrf = await login_admin(email="comp@x.com", role=AdminRole.compliance)
    await _review_and_hold(client, db, csrf, user)
    TransactionService(db=db).create(user_id=user.id, type=TransactionType.airtime,
                                     amount=Decimal("100.00"), meta={})
    await client.post(f"{API}/notes", json={"target_type": "user", "target_id": str(user.id),
                                            "body": "called customer"}, headers=_h(csrf))
    r = await client.get(f"{API}/users/{user.id}/timeline")
    assert r.status_code == 200, r.text
    kinds = {i["kind"] for i in r.json()["data"]["items"]}
    assert {"transaction", "payment_hold", "payment_review", "note"} <= kinds
    ats = [i["at"] for i in r.json()["data"]["items"]]
    assert ats == sorted(ats, reverse=True)

    csrf = await login_admin(email="sup@x.com", role=AdminRole.support)
    r = await client.get(f"{API}/users/{user.id}/timeline")
    kinds = {i["kind"] for i in r.json()["data"]["items"]}
    assert "payment_hold" not in kinds and "payment_review" not in kinds
    assert db.query(TransactionHold).count() == 1
