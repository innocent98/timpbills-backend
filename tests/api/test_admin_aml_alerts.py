"""AML rules and alerts over HTTP (AML plan Task 7)."""

import pathlib
import uuid

import pytest

from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.aml_alert import AmlAlert
from app.db.models.aml_rule import AmlRule
from app.services.aml.alert_service import AlertCandidate, AlertService
from app.services.aml.rules import REGISTRY
from tests.services.aml._data import make_user, seed_rules

API = "/api/v1/admin"


def _h(csrf):
    return {"X-CSRF-Token": csrf}


def _alert(db, user, rule="R01", severity="medium", shadow=False) -> AmlAlert:
    alert = AlertService.raise_alert(
        db,
        AlertCandidate(rule, user.id if user else None, severity, uuid.uuid4().hex, {"n": 1}),
        shadow,
    )
    db.commit()
    return alert


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [AdminRole.support, AdminRole.finance])
async def test_support_cannot_see_alerts(admin_ctx, login_admin, role):
    client, db, _ = admin_ctx
    seed_rules(db)
    alert = _alert(db, make_user(db))
    csrf = await login_admin(role=role)
    for method, path, body in (
        ("GET", "/aml/alerts", None),
        ("GET", f"/aml/alerts/{alert.id}", None),
        ("GET", "/aml/rules", None),
        ("PATCH", f"/aml/alerts/{alert.id}", {"status": "in_review"}),
        ("PUT", "/aml/rules/R01", {"enabled": False, "reason": "abc"}),
    ):
        r = await client.request(method, API + path, json=body, headers=_h(csrf))
        assert r.status_code == 403, (method, path, r.text)
        assert r.json()["error"]["code"] == "ADMIN_FORBIDDEN"


@pytest.mark.asyncio
async def test_queue_filters_counts_and_detail_is_audited(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    seed_rules(db)
    user = make_user(db)
    mine = _alert(db, user, severity="high")
    _alert(db, user, shadow=True)
    await login_admin(role=AdminRole.compliance)

    data = (await client.get(f"{API}/aml/alerts")).json()["data"]
    assert data["total"] == 2 and data["counts"] == {"open": 1, "overdue": 0}
    data = (await client.get(f"{API}/aml/alerts?shadow=false&severity=high")).json()["data"]
    [item] = data["items"]
    assert item["id"] == str(mine.id) and item["rule_name"] == REGISTRY["R01"].name
    assert item["user"] == {"id": str(user.id), "full_name": "Ada Obi"}
    assert (await client.get(f"{API}/aml/alerts?status=bogus")).status_code == 400

    r = await client.get(f"{API}/aml/alerts/{mine.id}")
    assert r.status_code == 200, r.text
    detail = r.json()["data"]
    assert detail["customer"]["phone_masked"].startswith("8")
    assert user.phone not in r.text and user.email not in r.text
    assert [a["rule_code"] for a in detail["other_alerts"]] == ["R01"]
    assert db.query(AdminAuditLog).filter_by(action="aml.alert.view").count() == 1
    assert (await client.get(f"{API}/aml/alerts/{uuid.uuid4()}")).status_code == 404

    r = await client.get(f"{API}/users/{user.id}/timeline")
    assert [i["kind"] for i in r.json()["data"]["items"]].count("aml_alert") == 2


@pytest.mark.asyncio
async def test_assign_review_and_close(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    seed_rules(db)
    alert = _alert(db, make_user(db))
    csrf = await login_admin(role=AdminRole.compliance)
    me = db.query(AdminUser).filter_by(email="ops@x.com").one()
    url = f"{API}/aml/alerts/{alert.id}"

    async def patch(body):
        return await client.patch(url, json=body, headers=_h(csrf))

    r = await patch({"assigned_to": str(me.id), "status": "in_review"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["assigned_to"] == str(me.id)
    r = await patch({"status": "closed_no_action"})
    assert r.json()["error"]["code"] == "REASON_REQUIRED"
    r = await patch({"closing_note": "note without closing"})
    assert r.json()["error"]["code"] == "NOTE_ONLY_ON_CLOSE"
    r = await patch({"assigned_to": str(uuid.uuid4())})
    assert r.json()["error"]["code"] == "ASSIGNEE_INVALID"
    r = await patch({"status": "escalated"})
    assert r.status_code == 422
    r = await patch({"status": "closed_false_positive", "closing_note": "salary run"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["closed_by"] == str(me.id)
    r = await patch({"status": "in_review"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "ALERT_CLOSED"
    assert db.query(AdminAuditLog).filter_by(action="aml.alert.update").count() == 2


@pytest.mark.asyncio
async def test_rule_change_needs_a_second_admin(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    seed_rules(db)
    csrf = await login_admin(email="comp@x.com", role=AdminRole.compliance)

    r = await client.get(f"{API}/aml/rules")
    data = r.json()["data"]
    assert data["engine_mode"] == "off" and len(data["rules"]) == 14

    body = {"params": {"per_hour": 6}, "reason": "too many misses"}
    r = await client.put(f"{API}/aml/rules/R01", json=body, headers=_h(csrf))
    assert r.status_code == 202, r.text
    approval_id = r.json()["data"]["approval"]["id"]
    assert db.get(AmlRule, "R01").params["per_hour"] == 10
    r = await client.put(f"{API}/aml/rules/R01", json=body, headers=_h(csrf))
    assert r.json()["error"]["code"] == "APPROVAL_ALREADY_PENDING"
    r = await client.post(f"{API}/approvals/{approval_id}/approve", json={}, headers=_h(csrf))
    assert r.status_code == 403  # compliance asks, only a super admin approves

    csrf = await login_admin(email="boss@x.com")
    r = await client.post(f"{API}/approvals/{approval_id}/approve", json={}, headers=_h(csrf))
    assert r.status_code == 200, r.text
    db.expire_all()
    row = db.get(AmlRule, "R01")
    assert row.params == {"per_hour": 6, "per_day": 30} and row.version == 2
    assert db.query(AdminAuditLog).filter_by(action="aml.rule.update").count() == 1


@pytest.mark.asyncio
async def test_rule_change_asked_against_an_old_version_is_refused(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    seed_rules(db)
    csrf = await login_admin(email="comp@x.com", role=AdminRole.compliance)
    r = await client.put(
        f"{API}/aml/rules/R01", json={"severity": "high", "reason": "abc"}, headers=_h(csrf)
    )
    approval_id = r.json()["data"]["approval"]["id"]
    db.get(AmlRule, "R01").version = 5
    db.commit()
    csrf = await login_admin(email="boss@x.com")
    r = await client.post(f"{API}/approvals/{approval_id}/approve", json={}, headers=_h(csrf))
    assert r.status_code == 409 and r.json()["error"]["code"] == "RULE_CHANGED", r.text
    db.expire_all()
    assert db.get(AmlRule, "R01").severity == "medium"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,body,status,code",
    [
        ("R99", {"enabled": False}, 404, "RULE_NOT_FOUND"),
        ("R01", {"action": "hold"}, 422, "RULE_ACTION_NOT_SUPPORTED"),
        ("R01", {"params": {"per_hour": 1}}, 422, "RULE_INVALID"),
        ("R01", {"enabled": True}, 409, "RULE_UNCHANGED"),
    ],
)
async def test_rule_change_errors(admin_ctx, login_admin, path, body, status, code):
    client, db, _ = admin_ctx
    seed_rules(db)
    csrf = await login_admin(role=AdminRole.compliance)
    r = await client.put(
        f"{API}/aml/rules/{path}", json={**body, "reason": "abc"}, headers=_h(csrf)
    )
    assert (r.status_code, r.json()["error"]["code"]) == (status, code), r.text


def test_alert_never_in_customer_apis():
    """No customer route, notification or customer service reads alerts."""
    root = pathlib.Path("app")
    customer = [
        p for p in (root / "api/v1/endpoints").glob("*.py") if not p.name.startswith("admin")
    ] + list((root / "services").glob("*notification*.py"))
    assert len(customer) > 20
    for path in customer:
        text = path.read_text()
        for name in ("aml_alert", "AmlAlert", "services.aml", "aml_rule", "AmlRule"):
            assert name not in text, f"{path} reads {name}"
    # And the monitoring code never messages a customer.
    for path in (root / "services/aml").rglob("*.py"):
        text = path.read_text()
        assert "notification_service" not in text and "notify_user" not in text, path


@pytest.mark.asyncio
async def test_alert_to_case_escalates_it_once(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    seed_rules(db)
    user = make_user(db)
    alert = _alert(db, user, severity="high")
    csrf = await login_admin(role=AdminRole.compliance)
    url = f"{API}/aml/alerts/{alert.id}/to-case"
    r = await client.post(url, json={"note": "Looks like layering"}, headers=_h(csrf))
    assert r.status_code == 201, r.text
    case = r.json()["data"]
    assert case["source"] == "alert" and case["priority"] == "high"
    detail = (await client.get(f"{API}/aml/alerts/{alert.id}")).json()["data"]
    assert detail["status"] == "escalated" and detail["case_id"] == case["id"]
    assert [c["id"] for c in detail["cases"]] == [case["id"]]
    assert detail["customer"]["aml_risk_rating"] == "low"
    r = await client.post(url, json={}, headers=_h(csrf))
    assert r.status_code == 409 and r.json()["error"]["code"] == "ALERT_IN_OTHER_CASE"


@pytest.mark.asyncio
async def test_a_closed_or_system_alert_cannot_become_a_case(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    seed_rules(db)
    closed = _alert(db, make_user(db))
    closed.status = "closed_no_action"
    db.commit()
    system = _alert(db, None, rule="R14", severity="high")
    csrf = await login_admin(role=AdminRole.compliance)
    for alert, code in ((closed, "ALERT_CLOSED"), (system, "ALERT_NO_CUSTOMER")):
        r = await client.post(f"{API}/aml/alerts/{alert.id}/to-case", json={}, headers=_h(csrf))
        assert r.json()["error"]["code"] == code, r.text
    r = await client.post(f"{API}/aml/alerts/nope/to-case", json={}, headers=_h(csrf))
    assert r.status_code == 404
