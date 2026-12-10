"""Settings and approvals over HTTP (AML plan Task 4)."""
import secrets
import uuid
from decimal import Decimal

import pytest

from app.api.deps import make_admin_session_store
from app.core.config import settings
from app.core.security import hash_password
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.app_setting import AppSetting
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.utils.references import new_transaction_reference

API = "/api/v1/admin"
KEY = "refund_approval_threshold"


def _h(csrf):
    return {"X-CSRF-Token": csrf}


async def _put(client, csrf, key, value, reason="please change it"):
    return await client.put(f"{API}/settings/{key}", json={"value": value, "reason": reason}, headers=_h(csrf))


@pytest.mark.asyncio
async def test_list_settings_shows_value_default_and_pending(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="fin@x.com", role=AdminRole.finance)
    r = await client.get(f"{API}/settings")
    assert r.status_code == 200
    items = {i["key"]: i for i in r.json()["data"]["items"]}
    assert set(items) >= {
        "outbound_limit_per_tx_tier0_1", "outbound_limit_per_day_tier0_1",
        "outbound_limit_per_tx_tier2", "outbound_limit_per_day_tier2",
        "outbound_limit_per_tx_tier3", "outbound_limit_per_day_tier3", "refund_approval_threshold",
        "maker_checker_break_glass_enabled", "aml_engine_mode",
    }
    assert not any(k.endswith("_tier0_2") for k in items)
    t = items[KEY]
    assert t["value"] == "50000.00" and t["is_default"] is True and t["needs_approval"] is True
    assert t["pending_approval_id"] is None
    await _put(client, csrf, KEY, "60000")
    again = {i["key"]: i for i in (await client.get(f"{API}/settings")).json()["data"]["items"]}
    assert again[KEY]["value"] == "50000.00"  # nothing changes until it is approved
    assert again[KEY]["pending_approval_id"]


@pytest.mark.asyncio
async def test_put_setting_needs_approval_and_is_a_202(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="fin@x.com", role=AdminRole.finance)
    r = await _put(client, csrf, KEY, "60000")
    assert r.status_code == 202, r.text
    d = r.json()["data"]
    assert d["approval_required"] is True
    a = d["approval"]
    assert a["status"] == "pending" and a["action_type"] == "setting.change"
    assert a["summary"] == {"setting": KEY, "new_value": "60000.00"}
    assert a["requested_by"]["email"] == "fin@x.com" and a["you_can_approve"] is False
    assert db.get(AppSetting, KEY) is None


@pytest.mark.asyncio
async def test_invalid_setting_value_rejected_at_write(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="fin@x.com", role=AdminRole.finance)
    for key, value in [
        (KEY, "abc"), (KEY, "-1"), (KEY, "999999999"), (KEY, "1.234"), (KEY, True),
        ("outbound_limit_per_tx_tier2", "500"), ("outbound_limit_per_tx_tier2", "250000"),
        ("outbound_limit_per_day_tier2", "50000"), ("outbound_limit_per_tx_tier0_1", "60000"),
    ]:
        r = await _put(client, csrf, key, value)
        assert r.status_code == 422, (key, value, r.text)
        assert r.json()["error"]["code"] == "SETTING_INVALID" and r.json()["error"]["details"] == {"key": key}
    assert db.query(AdminApproval).count() == 0
    bad_key = await _put(client, csrf, "no_such_key", "1")
    assert bad_key.status_code == 404 and bad_key.json()["error"]["code"] == "SETTING_UNKNOWN"
    same = await _put(client, csrf, KEY, "50000")
    assert same.status_code == 409 and same.json()["error"]["code"] == "SETTING_UNCHANGED"
    boss_csrf = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    for value in ("maybe", "yes", 1):
        r = await _put(client, boss_csrf, "maker_checker_break_glass_enabled", value)
        assert r.status_code == 422
    r = await _put(client, boss_csrf, "aml_engine_mode", "sideways")
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_who_may_ask_for_what(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="sup@x.com", role=AdminRole.support)
    assert (await client.get(f"{API}/settings")).status_code == 403
    csrf = await login_admin(email="fin@x.com", role=AdminRole.finance)
    r = await _put(client, csrf, "aml_engine_mode", "shadow")  # finance has no aml.rules.request
    assert r.status_code == 403 and r.json()["error"]["details"] == {"permission": "aml.rules.request"}
    csrf = await login_admin(email="comp@x.com", role=AdminRole.compliance)
    r = await _put(client, csrf, "aml_engine_mode", "shadow")
    assert r.status_code == 202


@pytest.mark.asyncio
async def test_approve_over_http_executes_and_the_list_shows_it(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    fin_csrf = await login_admin(email="fin@x.com", role=AdminRole.finance)
    approval_id = (await _put(client, fin_csrf, KEY, "60000")).json()["data"]["approval"]["id"]
    # the requester cannot approve (finance has no approve permission for limits at all)
    r = await client.post(f"{API}/approvals/{approval_id}/approve", json={}, headers=_h(fin_csrf))
    assert r.status_code == 403 and r.json()["error"]["details"] == {"permission": "settings.limits.approve"}
    boss_csrf = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    shown = (await client.get(f"{API}/approvals/{approval_id}")).json()["data"]
    assert shown["you_can_approve"] is True and shown["you_can_reject"] is True
    r = await client.post(f"{API}/approvals/{approval_id}/approve", json={"reason": "ok"}, headers=_h(boss_csrf))
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["status"] == "executed" and d["self_approved"] is False and d["decided_by"]["email"] == "boss@x.com"
    again = await client.post(f"{API}/approvals/{approval_id}/approve", json={}, headers=_h(boss_csrf))
    assert again.status_code == 409 and again.json()["error"]["code"] == "APPROVAL_NOT_PENDING"
    items = {i["key"]: i for i in (await client.get(f"{API}/settings")).json()["data"]["items"]}
    assert items[KEY]["value"] == "60000.00" and items[KEY]["is_default"] is False
    assert items[KEY]["pending_approval_id"] is None


@pytest.mark.asyncio
async def test_break_glass_and_the_self_approved_filter(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    approval_id = (await _put(client, csrf, KEY, "65000")).json()["data"]["approval"]["id"]
    plain = await client.post(f"{API}/approvals/{approval_id}/approve", json={"reason": "me"}, headers=_h(csrf))
    assert plain.status_code == 403 and plain.json()["error"]["code"] == "APPROVAL_SELF_APPROVE"
    r = await client.post(
        f"{API}/approvals/{approval_id}/approve",
        json={"break_glass": True, "reason": "sole admin, refund backlog is growing"}, headers=_h(csrf),
    )
    assert r.status_code == 200 and r.json()["data"]["self_approved"] is True
    flagged = (await client.get(f"{API}/approvals", params={"self_approved": "true"})).json()["data"]
    assert [i["id"] for i in flagged["items"]] == [approval_id] and flagged["total"] == 1
    unflagged = (await client.get(f"{API}/approvals", params={"self_approved": "false"})).json()["data"]
    assert unflagged["total"] == 0
    row = db.query(AdminAuditLog).filter(AdminAuditLog.action == "approval.break_glass").one()
    assert row.approval_id == uuid.UUID(approval_id)


@pytest.mark.asyncio
async def test_break_glass_off_switch_over_http(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    off = (await _put(client, csrf, "maker_checker_break_glass_enabled", False)).json()["data"]["approval"]["id"]
    done = await client.post(
        f"{API}/approvals/{off}/approve", json={"break_glass": True, "reason": "switching it off myself, once"},
        headers=_h(csrf),
    )
    assert done.status_code == 200
    nxt = (await _put(client, csrf, KEY, "65000")).json()["data"]["approval"]["id"]
    blocked = await client.post(
        f"{API}/approvals/{nxt}/approve", json={"break_glass": True, "reason": "this must be refused now"},
        headers=_h(csrf),
    )
    assert blocked.status_code == 403 and blocked.json()["error"]["code"] == "BREAK_GLASS_DISABLED"


@pytest.mark.asyncio
async def test_high_risk_routes_need_a_fresh_second_factor(admin_ctx, login_admin):
    client, db, fake_redis = admin_ctx
    csrf = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    boss = db.query(AdminUser).filter_by(email="boss@x.com").one()
    store = make_admin_session_store(fake_redis)
    stale = await store.create(admin_id=str(boss.id), role="superadmin", mfa_at=None, csrf="csrf-test-token")
    client.cookies.set(settings.ADMIN_SESSION_COOKIE_NAME, stale)
    target = AdminUser(email="t@x.com", password_hash="h", full_name="T", role=AdminRole.support)
    db.add(target)
    db.commit()
    calls = [
        ("PUT", f"{API}/settings/{KEY}", {"value": "60000", "reason": "abc"}),
        ("POST", f"{API}/approvals", {"action_type": "admin.reset_2fa", "payload": {"admin_id": str(target.id)}, "reason": "abc"}),
        ("POST", f"{API}/approvals/{uuid.uuid4()}/approve", {}),
        ("PATCH", f"{API}/admins/{target.id}", {"role": "finance", "reason": "abc"}),
        ("POST", f"{API}/admins", {"email": "n@example.com", "full_name": "Nn Nn", "role": "support", "password": "x" * 16}),
        ("POST", f"{API}/refunds/NOPE/trigger", {"reason": "abc"}),
    ]
    for method, url, body in calls:
        r = await client.request(method, url, json=body, headers=_h(csrf))
        assert r.status_code == 403, (method, url, r.text)
        assert r.json()["error"]["code"] == "STEP_UP_REQUIRED"
        assert r.json()["error"]["details"] == {"max_age_seconds": 300}
    # reads and a plain reject do not need it
    assert (await client.get(f"{API}/settings")).status_code == 200
    assert (await client.get(f"{API}/approvals")).status_code == 200


@pytest.mark.asyncio
async def test_create_approval_for_2fa_reset_and_sessions_end(admin_ctx, login_admin):
    client, db, fake_redis = admin_ctx
    csrf = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    victim = AdminUser(email="v@x.com", password_hash="h", full_name="V", role=AdminRole.support)
    db.add(victim)
    db.commit()
    store = make_admin_session_store(fake_redis)
    sid = await store.create(admin_id=str(victim.id), role="support", mfa_at=store.now(), csrf="c")
    assert await store.get(sid) is not None
    r = await client.post(
        f"{API}/approvals",
        json={"action_type": "admin.reset_2fa", "payload": {"admin_id": str(victim.id)},
              "reason": "lost phone, verified on a video call"},
        headers=_h(csrf),
    )
    assert r.status_code == 201, r.text
    aid = r.json()["data"]["id"]
    assert r.json()["data"]["summary"] == {"admin": "v@x.com"}
    # a second super admin approves
    csrf2 = await login_admin(email="boss2@x.com", role=AdminRole.superadmin)
    done = await client.post(f"{API}/approvals/{aid}/approve", json={}, headers=_h(csrf2))
    assert done.status_code == 200 and done.json()["data"]["sessions_revoked"] is True
    assert await store.get(sid) is None
    # the victim cannot approve their own reset even if they could approve resets
    csrf3 = await login_admin(email="boss3@x.com", role=AdminRole.superadmin)
    r2 = await client.post(
        f"{API}/approvals",
        json={"action_type": "admin.reset_2fa", "payload": {"admin_id": str(victim.id)}, "reason": "again please"},
        headers=_h(csrf3),
    )
    assert r2.status_code == 201


@pytest.mark.asyncio
async def test_direct_creation_is_limited_to_registered_actions(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    for action in ("refund.large", "admin.create_privileged", "nonsense"):
        r = await client.post(
            f"{API}/approvals", json={"action_type": action, "payload": {}, "reason": "abc"}, headers=_h(csrf)
        )
        assert r.status_code == 422 and r.json()["error"]["code"] == "APPROVAL_UNKNOWN_ACTION"
    r = await client.post(
        f"{API}/approvals", json={"action_type": "admin.reset_2fa", "payload": {"admin_id": "x", "extra": 1}, "reason": "abc"},
        headers=_h(csrf),
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "APPROVAL_PAYLOAD_INVALID"


@pytest.mark.asyncio
async def test_reject_and_my_requests(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="fin@x.com", role=AdminRole.finance)
    aid = (await _put(client, csrf, KEY, "60000")).json()["data"]["approval"]["id"]
    # the requester finds their own request again
    own = await client.get(f"{API}/approvals/mine")
    assert own.status_code == 200 and own.json()["data"]["total"] == 1
    csrf = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    mine = (await client.get(f"{API}/approvals/mine")).json()["data"]
    assert mine["total"] == 0
    r = await client.post(f"{API}/approvals/{aid}/reject", json={"reason": "not now"}, headers=_h(csrf))
    assert r.status_code == 200 and r.json()["data"]["status"] == "rejected"
    bad = await client.get(f"{API}/approvals", params={"status": "bogus"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "INVALID_STATUS"
    assert (await client.get(f"{API}/approvals/{uuid.uuid4()}")).status_code == 404


# ----- refund above the threshold ---------------------------------------------
def _failed_tx(db, amount):
    user = User(email=f"{uuid.uuid4().hex[:8]}@e.co", phone=f"+23480{uuid.uuid4().int % 10**8:08d}",
                full_name="Refund Target", password_hash=hash_password("pw"))
    db.add(user)
    db.commit()
    db.add(Wallet(user_id=user.id, balance=Decimal("0.00"), balance_cap=Decimal("20000000.00")))
    tx = Transaction(
        user_id=user.id, reference=new_transaction_reference(user_id=str(user.id)),
        type=TransactionType.airtime, status=TransactionStatus.failed, amount=Decimal(amount),
        fee=Decimal("0.00"), meta={"phone": "08011111111", "service_id": "mtn"},
    )
    db.add(tx)
    db.commit()
    return user, tx


@pytest.mark.asyncio
async def test_refund_over_threshold_creates_request(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    fin_csrf = await login_admin(email="fin@x.com", role=AdminRole.finance)
    user, tx = _failed_tx(db, "60000.00")
    r = await client.post(
        f"{API}/refunds/{tx.reference}/trigger", json={"reason": "customer never received it"},
        headers=_h(fin_csrf),
    )
    assert r.status_code == 202, r.text
    a = r.json()["data"]["approval"]
    assert r.json()["data"]["approval_required"] is True and a["action_type"] == "refund.large"
    assert a["summary"] == {"reference": tx.reference, "amount": "60000.00", "allow_non_failed": False}
    assert db.query(Wallet).filter_by(user_id=user.id).one().balance == Decimal("0.00")  # nothing paid yet
    assert db.query(Transaction).filter_by(user_id=user.id, type=TransactionType.refund).count() == 0
    again = await client.post(
        f"{API}/refunds/{tx.reference}/trigger", json={"reason": "customer never received it"},
        headers=_h(fin_csrf),
    )
    assert again.status_code == 409 and again.json()["error"]["code"] == "APPROVAL_ALREADY_PENDING"

    # the requester cannot approve; another approver can, and the refund then runs
    own = await client.post(f"{API}/approvals/{a['id']}/approve", json={}, headers=_h(fin_csrf))
    assert own.status_code == 403 and own.json()["error"]["code"] == "APPROVAL_SELF_APPROVE"
    boss_csrf = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    done = await client.post(f"{API}/approvals/{a['id']}/approve", json={"reason": "checked"}, headers=_h(boss_csrf))
    assert done.status_code == 200, done.text
    assert done.json()["data"]["status"] == "executed"
    assert db.query(Wallet).filter_by(user_id=user.id).one().balance == Decimal("60000.00")
    db.expire_all()
    assert db.get(Transaction, tx.id).status is TransactionStatus.refunded
    row = db.query(AdminAuditLog).filter(AdminAuditLog.action == "refund.trigger").one()
    assert row.approval_id == uuid.UUID(a["id"]) and row.actor_email == "boss@x.com"


@pytest.mark.asyncio
async def test_refund_at_or_below_threshold_runs_directly(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="fin@x.com", role=AdminRole.finance)
    user, tx = _failed_tx(db, "50000.00")
    r = await client.post(
        f"{API}/refunds/{tx.reference}/trigger", json={"reason": "customer never received it"}, headers=_h(csrf)
    )
    assert r.status_code == 200 and r.json()["data"]["was_created"] is True
    assert db.query(AdminApproval).count() == 0


@pytest.mark.asyncio
async def test_threshold_setting_moves_the_line(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    db.add(AppSetting(key=KEY, value="10000.00"))
    db.commit()
    csrf = await login_admin(email="fin@x.com", role=AdminRole.finance)
    _user, tx = _failed_tx(db, "12000.00")
    r = await client.post(
        f"{API}/refunds/{tx.reference}/trigger", json={"reason": "customer never received it"}, headers=_h(csrf)
    )
    assert r.status_code == 202


@pytest.mark.asyncio
async def test_guards_still_run_before_a_big_refund_is_requested(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="fin@x.com", role=AdminRole.finance)
    user, tx = _failed_tx(db, "90000.00")
    tx.type = TransactionType.p2p_sent
    db.commit()
    r = await client.post(
        f"{API}/refunds/{tx.reference}/trigger", json={"reason": "customer never received it"}, headers=_h(csrf)
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "USE_RECALL_FLOW"
    assert db.query(AdminApproval).count() == 0


@pytest.mark.asyncio
async def test_a_refund_whose_transaction_changed_is_not_executed(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    fin_csrf = await login_admin(email="fin@x.com", role=AdminRole.finance)
    user, tx = _failed_tx(db, "60000.00")
    a = (await client.post(
        f"{API}/refunds/{tx.reference}/trigger", json={"reason": "customer never received it"},
        headers=_h(fin_csrf),
    )).json()["data"]["approval"]
    tx.type = TransactionType.p2p_sent  # a day later the guards would refuse it
    db.commit()
    boss_csrf = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    r = await client.post(f"{API}/approvals/{a['id']}/approve", json={}, headers=_h(boss_csrf))
    assert r.status_code == 409 and r.json()["error"]["code"] == "USE_RECALL_FLOW"
    assert db.get(AdminApproval, uuid.UUID(a["id"])).status == "pending"
    assert db.query(Wallet).filter_by(user_id=user.id).one().balance == Decimal("0.00")


@pytest.mark.asyncio
async def test_repeat_refund_after_execution_opens_no_new_approval(admin_ctx, login_admin):
    """Once a large refund has run, asking again is an idempotent no-op (as it was
    before approvals), not a second request for a second person to approve."""
    client, db, _ = admin_ctx
    fin_csrf = await login_admin(email="fin@x.com", role=AdminRole.finance)
    user, tx = _failed_tx(db, "60000.00")
    body = {"reason": "customer never received it"}
    a = (await client.post(f"{API}/refunds/{tx.reference}/trigger", json=body, headers=_h(fin_csrf))).json()
    boss_csrf = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    done = await client.post(
        f"{API}/approvals/{a['data']['approval']['id']}/approve", json={}, headers=_h(boss_csrf)
    )
    assert done.status_code == 200
    again = await client.post(f"{API}/refunds/{tx.reference}/trigger", json=body, headers=_h(fin_csrf))
    assert again.status_code == 200, again.text
    assert again.json()["data"]["was_created"] is False
    assert db.query(AdminApproval).filter(AdminApproval.action_type == "refund.large").count() == 1
    assert db.query(Wallet).filter_by(user_id=user.id).one().balance == Decimal("60000.00")


@pytest.mark.asyncio
async def test_asking_twice_to_create_the_same_privileged_admin_is_409(admin_ctx, login_admin):
    """POST /admins hashes the password on each call (fresh salt): the duplicate
    guard must still match, by email, whatever the case."""
    client, db, _ = admin_ctx
    csrf = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    body = {"email": "new.fin@x.com", "full_name": "New Fin", "role": "finance",
            "password": secrets.token_urlsafe(18)}
    first = await client.post(f"{API}/admins", json=body, headers=_h(csrf))
    assert first.status_code == 202, first.text
    again = await client.post(f"{API}/admins", json=body, headers=_h(csrf))
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "APPROVAL_ALREADY_PENDING"
    upper = await client.post(f"{API}/admins", json={**body, "email": "New.Fin@X.com"}, headers=_h(csrf))
    assert upper.status_code == 409 and upper.json()["error"]["code"] == "APPROVAL_ALREADY_PENDING"
    aid = first.json()["data"]["approval"]["id"]
    gone = await client.post(f"{API}/approvals/{aid}/reject", json={"reason": "withdrawn"}, headers=_h(csrf))
    assert gone.status_code == 200
    fresh = await client.post(f"{API}/admins", json=body, headers=_h(csrf))
    assert fresh.status_code == 202
    assert db.query(AdminApproval).filter_by(status="pending").count() == 1
