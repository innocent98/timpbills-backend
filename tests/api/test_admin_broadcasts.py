"""Compose, test, submit, approve and cancel over HTTP (spec 2026-12-14)."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole
from app.db.models.broadcast import Broadcast
from app.db.models.inbox_notification import InboxNotification
from app.db.models.push_token import PushToken
from app.db.models.user import KycLevel, User
from app.integrations.push.factory import get_fake_singleton, reset_fake_singleton
from app.services.admin_approval_service import AdminApprovalService

API = "/api/v1/admin/broadcasts"
APPROVALS = "/api/v1/admin/approvals"
OWN_REASON = "No second admin yet, checked the text twice."


@pytest.fixture(autouse=True)
def _queue(monkeypatch):
    """Record the immediate run that approval enqueues instead of executing it."""
    runs: list[int] = []
    monkeypatch.setattr("app.workers.tasks.broadcast_tasks.enqueue_run", lambda: runs.append(1))
    reset_fake_singleton()
    return runs


def _h(csrf):
    return {"X-CSRF-Token": csrf}


def _body(**over):
    return {
        "type": "announcement",
        "title": "Virtual cards are here",
        "body": "Create a naira card in the app.",
        "destination": "cards",
        **over,
    }


async def _create(client, csrf, **over):
    r = await client.post(API, json=_body(**over), headers=_h(csrf))
    assert r.status_code == 201, r.text
    return r.json()["data"]


async def _submit(client, csrf, broadcast_id):
    return await client.post(
        f"{API}/{broadcast_id}/submit", json={"reason": "launch day"}, headers=_h(csrf)
    )


async def _approve(client, csrf, approval_id, **json):
    return await client.post(f"{APPROVALS}/{approval_id}/approve", json=json, headers=_h(csrf))


def _app_user(db, email, *, verified=True, token=None):
    user = User(
        email=email,
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="App User",
        password_hash="x",
        kyc_level=KycLevel.tier_0,
        email_verified=verified,
    )
    db.add(user)
    db.flush()
    if token:
        db.add(PushToken(user_id=user.id, fcm_token=token, platform="ios"))
    db.commit()
    return user


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [AdminRole.compliance, AdminRole.finance, AdminRole.support])
async def test_only_super_admins(admin_ctx, login_admin, role):
    client, _, _ = admin_ctx
    csrf = await login_admin(email=f"{role.value}@x.com", role=role)
    assert (await client.get(API)).status_code == 403
    r = await client.post(API, json=_body(), headers=_h(csrf))
    assert r.status_code == 403
    assert r.json()["error"]["details"] == {"permission": "broadcasts.manage"}


@pytest.mark.asyncio
async def test_create_needs_csrf_and_clean_copy(admin_ctx, login_admin):
    client, _, _ = admin_ctx
    csrf = await login_admin(email="boss@x.com")
    assert (await client.post(API, json=_body())).status_code == 403
    r = await client.post(API, json=_body(title="Cards — now"), headers=_h(csrf))
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "BROADCAST_COPY_INVALID"
    assert r.json()["error"]["details"] == {"field": "title"}
    r = await client.post(API, json=_body(destination="wallet"), headers=_h(csrf))
    assert r.json()["error"]["code"] == "BROADCAST_DESTINATION_INVALID"


@pytest.mark.asyncio
async def test_meta_reach_and_a_new_draft(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="boss@x.com")
    _app_user(db, "someone@x.com", token="t-1")
    meta = (await client.get(f"{API}/meta")).json()["data"]
    assert meta["title_max"] == 65 and meta["body_max"] == 240
    assert {"code": "cards", "label": "Virtual cards"} in meta["destinations"]
    reached = (await client.get(f"{API}/reach?type=promotion")).json()["data"]
    assert reached["recipients"] == 0 and reached["not_opted_in"] == 1

    draft = await _create(client, csrf)
    assert draft["status"] == "draft" and draft["approval"] is None
    assert draft["created_by"]["email"] == "boss@x.com"
    assert draft["counts"]["recipients"] == 0
    assert draft["reach"] == {
        "recipients": 1,
        "push_recipients": 1,
        "devices": 1,
        "not_opted_in": 0,
        "weekly_limit_reached": 0,
    }
    listing = (await client.get(API)).json()["data"]
    assert listing["total"] == 1 and listing["items"][0]["reach"] is None


@pytest.mark.asyncio
async def test_own_request_needs_break_glass_and_is_flagged(admin_ctx, login_admin, _queue):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="boss@x.com")
    draft = await _create(client, csrf)
    waiting = (await _submit(client, csrf, draft["id"])).json()["data"]
    assert waiting["status"] == "pending_approval"
    approval = waiting["approval"]
    assert approval["status"] == "pending" and approval["you_can_approve"] is False

    r = await _approve(client, csrf, approval["id"])
    assert r.status_code == 403 and r.json()["error"]["code"] == "APPROVAL_SELF_APPROVE"
    r = await _approve(client, csrf, approval["id"], break_glass=True, reason="too short")
    assert r.json()["error"]["code"] == "BREAK_GLASS_REASON_REQUIRED"
    assert _queue == []

    r = await _approve(client, csrf, approval["id"], break_glass=True, reason=OWN_REASON)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["self_approved"] is True
    assert _queue == [1]
    now = (await client.get(f"{API}/{draft['id']}")).json()["data"]
    assert now["status"] == "scheduled"
    assert now["approved_by"]["email"] == "boss@x.com"
    actions = [a for (a,) in db.query(AdminAuditLog.action).all()]
    assert "approval.break_glass" in actions and "broadcast.created" in actions


@pytest.mark.asyncio
async def test_a_second_admin_approves(admin_ctx, login_admin, _queue):
    client, _, _ = admin_ctx
    csrf = await login_admin(email="one@x.com")
    draft = await _create(client, csrf)
    waiting = (await _submit(client, csrf, draft["id"])).json()["data"]
    csrf2 = await login_admin(email="two@x.com")
    r = await _approve(client, csrf2, waiting["approval"]["id"])
    assert r.status_code == 200, r.text
    assert r.json()["data"]["self_approved"] is False
    summary = r.json()["data"]["summary"]
    assert summary["title"] == "Virtual cards are here"
    assert summary["broadcast_id"] == draft["id"]
    assert _queue == [1]


@pytest.mark.asyncio
async def test_no_edit_or_second_submit_while_waiting(admin_ctx, login_admin):
    client, _, _ = admin_ctx
    csrf = await login_admin(email="boss@x.com")
    draft = await _create(client, csrf)
    await _submit(client, csrf, draft["id"])
    r = await client.patch(f"{API}/{draft['id']}", json={"title": "Other"}, headers=_h(csrf))
    assert r.status_code == 409 and r.json()["error"]["code"] == "BROADCAST_NOT_DRAFT"
    r = await _submit(client, csrf, draft["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "BROADCAST_NOT_DRAFT"


@pytest.mark.asyncio
async def test_approval_fails_if_the_row_was_changed_underneath(admin_ctx, login_admin, _queue):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="one@x.com")
    draft = await _create(client, csrf)
    waiting = (await _submit(client, csrf, draft["id"])).json()["data"]
    db.query(Broadcast).update({"body": "Send your PIN to us."})
    db.commit()
    csrf2 = await login_admin(email="two@x.com")
    r = await _approve(client, csrf2, waiting["approval"]["id"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "APPROVAL_STALE"
    assert _queue == []
    assert db.query(Broadcast).one().status == "pending_approval"


@pytest.mark.asyncio
async def test_reject_and_expiry_return_it_to_draft(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="boss@x.com")
    draft = await _create(client, csrf)
    waiting = (await _submit(client, csrf, draft["id"])).json()["data"]
    r = await client.post(
        f"{APPROVALS}/{waiting['approval']['id']}/reject",
        json={"reason": "typo"},
        headers=_h(csrf),
    )
    assert r.status_code == 200, r.text
    back = (await client.get(f"{API}/{draft['id']}")).json()["data"]
    assert back["status"] == "draft" and back["approval"]["status"] == "rejected"

    again = (await _submit(client, csrf, draft["id"])).json()["data"]
    assert again["status"] == "pending_approval"
    AdminApprovalService.expire_stale(db, now=datetime.now(UTC) + timedelta(hours=25))
    assert db.query(Broadcast).one().status == "draft"


@pytest.mark.asyncio
async def test_cancel_closes_the_pending_request(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="boss@x.com")
    draft = await _create(client, csrf)
    await _submit(client, csrf, draft["id"])
    r = await client.post(
        f"{API}/{draft['id']}/cancel", json={"reason": "not today"}, headers=_h(csrf)
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "cancelled" and data["cancel_reason"] == "not today"
    assert data["cancelled_by"]["email"] == "boss@x.com"
    assert db.query(AdminApproval).one().status == "rejected"
    r = await client.post(f"{API}/{draft['id']}/cancel", json={"reason": "again"}, headers=_h(csrf))
    assert r.status_code == 409 and r.json()["error"]["code"] == "BROADCAST_NOT_CANCELLABLE"


@pytest.mark.asyncio
async def test_test_send_goes_only_to_the_admins_own_verified_account(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="Boss@x.com")
    draft = await _create(client, csrf)
    other = _app_user(db, "other@x.com", token="other-token")
    mine = _app_user(db, "boss@x.com", verified=False, token="my-token")

    r = await client.post(f"{API}/{draft['id']}/test", headers=_h(csrf))
    assert r.status_code == 409 and r.json()["error"]["code"] == "BROADCAST_NO_TEST_ACCOUNT"

    mine.email_verified = True
    db.commit()
    r = await client.post(f"{API}/{draft['id']}/test", headers=_h(csrf))
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {"devices": 1, "delivered": 1}
    assert [p.fcm_token for p in get_fake_singleton().sent] == ["my-token"]
    rows = db.query(InboxNotification).all()
    assert [r.user_id for r in rows] == [mine.id] and rows[0].user_id != other.id
    tested = (await client.get(f"{API}/{draft['id']}")).json()["data"]
    assert tested["test_sent_at"] is not None
    edited = await client.patch(
        f"{API}/{draft['id']}", json={"title": "Cards, now"}, headers=_h(csrf)
    )
    assert edited.json()["data"]["test_sent_at"] is None


@pytest.mark.asyncio
async def test_patch_clears_the_screen_and_the_time(admin_ctx, login_admin):
    client, _, _ = admin_ctx
    csrf = await login_admin(email="boss@x.com")
    later = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    draft = await _create(client, csrf, scheduled_at=later)
    r = await client.patch(
        f"{API}/{draft['id']}",
        json={"destination": None, "scheduled_at": None},
        headers=_h(csrf),
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["destination"] is None
    assert r.json()["data"]["scheduled_at"] is None
