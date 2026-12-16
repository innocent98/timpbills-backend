"""RBAC for the admin API (AML plan Task 2, Review Focus 1: default deny)."""
import uuid

import pytest
from fastapi.routing import APIRoute

from app.api.deps import require_admin
from app.core.security import hash_password
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole, AdminUser
from app.main import app
from app.services.admin_permissions import PERMISSIONS

API = "/api/v1/admin"
ROLES = list(AdminRole)

# Routes that need an admin session but no specific permission (everyone signed in
# may call them), and the unauthenticated auth routes. Anything else must declare
# a permission with require_permission.
AUTHENTICATED_ONLY = {
    ("GET", "/api/v1/admin/me"),
    ("POST", "/api/v1/admin/2fa/step-up"),  # any signed-in admin re-proves their own code
}
# Reachable without a session: password step, second step, and 2FA enrolment (which
# is authorised by the single-purpose enrol token, not by a session).
PUBLIC = {
    ("POST", "/api/v1/admin/login"),
    ("POST", "/api/v1/admin/logout"),
    ("POST", "/api/v1/admin/login/2fa"),
    ("POST", "/api/v1/admin/2fa/enrol/start"),
    ("POST", "/api/v1/admin/2fa/enrol/confirm"),
}


def _permission_of(route: APIRoute) -> set[str]:
    found: set[str] = set()

    def walk(dep):
        perm = getattr(dep.call, "required_permission", None)
        if perm:
            found.add(perm)
        for sub in dep.dependencies:
            walk(sub)

    walk(route.dependant)
    return found


def _needs_admin(route: APIRoute) -> bool:
    def walk(dep):
        if dep.call is require_admin:
            return True
        return any(walk(s) for s in dep.dependencies)

    return walk(route.dependant)


def _admin_routes():
    for r in app.routes:
        if isinstance(r, APIRoute) and r.path.startswith(API):
            for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
                yield m, r


def test_no_mounted_sub_app_can_bypass_the_walk():
    """A Mount would hide its routes from the walk below, so none may exist."""
    from starlette.routing import Mount

    assert [r.path for r in app.routes if isinstance(r, Mount)] == []


def test_every_admin_route_declares_a_permission():
    """Review Focus 1: a route added without a permission is open to every admin.
    Walks EVERY route in the app (any prefix, e.g. a later /aml router): wherever
    ``require_admin`` is in the dependency tree, a permission must be too."""
    missing = []
    for r in app.routes:
        if not isinstance(r, APIRoute):
            continue
        for method in sorted(r.methods - {"HEAD", "OPTIONS"}):
            key = (method, r.path)
            if key in PUBLIC:
                continue
            if key in AUTHENTICATED_ONLY:
                assert _needs_admin(r), f"{key} must at least require an admin session"
                continue
            if (_needs_admin(r) or r.path.startswith(API)) and not _permission_of(r):
                missing.append(key)
    assert missing == [], f"admin routes without require_permission: {missing}"


# Golden table: a route moved to a weaker permission fails here and needs a reviewer.
GOLDEN = {
    ("POST", "/api/v1/admin/refunds/{reference}/trigger"): "refund.trigger",
    ("POST", "/api/v1/admin/users/{user_id}/resend-verification-email"): "users.edit",
    ("GET", "/api/v1/admin/refunds"): "tx.view",
    ("GET", "/api/v1/admin/overview"): "tx.view",
    ("GET", "/api/v1/admin/transactions"): "tx.view",
    ("GET", "/api/v1/admin/transactions/export"): "tx.export",
    ("GET", "/api/v1/admin/transactions/{reference}"): "tx.view",
    ("POST", "/api/v1/admin/transactions/{reference}/requery"): "tx.requery",
    ("GET", "/api/v1/admin/users"): "users.view",
    ("GET", "/api/v1/admin/notifications"): "users.view",
    ("GET", "/api/v1/admin/anchor/accounts"): "anchor.view",
    ("GET", "/api/v1/admin/anchor/drifts"): "anchor.view",
    ("GET", "/api/v1/admin/anchor/book-transfers"): "anchor.view",
    ("GET", "/api/v1/admin/anchor/nip-transfers"): "anchor.view",
    ("GET", "/api/v1/admin/anchor/migrations"): "anchor.view",
    ("POST", "/api/v1/admin/anchor/book-transfers/{transfer_id}/retry"): "anchor.retry",
    ("POST", "/api/v1/admin/anchor/drifts/{drift_id}/acknowledge"): "anchor.retry",
    ("GET", "/api/v1/admin/transfer-reports"): "reports.view",
    ("POST", "/api/v1/admin/transfer-reports/{report_id}/resolve"): "reports.resolve",
    # AML Task 9: recall. Hold also checks funds.hold inside the route.
    ("GET", "/api/v1/admin/transfer-reports/{report_id}"): "reports.view",
    ("POST", "/api/v1/admin/transfer-reports/{report_id}/status"): "reports.resolve",
    ("POST", "/api/v1/admin/transfer-reports/{report_id}/contact-recipient"): "reports.resolve",
    ("POST", "/api/v1/admin/transfer-reports/{report_id}/hold"): "recall.decide",
    ("POST", "/api/v1/admin/transfer-reports/{report_id}/decision"): "recall.decide",
    ("GET", "/api/v1/admin/users/{user_id}"): "users.view",
    ("PATCH", "/api/v1/admin/users/{user_id}"): "users.edit",
    ("GET", "/api/v1/admin/audit-log"): "audit.view_own",
    ("GET", "/api/v1/admin/audit-log/verify"): "audit.view",
    ("GET", "/api/v1/admin/admins"): "admins.manage",
    ("POST", "/api/v1/admin/admins"): "admins.manage",
    ("PATCH", "/api/v1/admin/admins/{admin_id}"): "admins.manage",
    ("GET", "/api/v1/admin/approvals"): "approvals.view",
    ("GET", "/api/v1/admin/approvals/mine"): "approvals.view_own",
    ("GET", "/api/v1/admin/approvals/{approval_id}"): "approvals.view",
    ("POST", "/api/v1/admin/approvals"): "approvals.view",
    ("POST", "/api/v1/admin/approvals/{approval_id}/approve"): "approvals.view",
    ("POST", "/api/v1/admin/approvals/{approval_id}/reject"): "approvals.view",
    ("GET", "/api/v1/admin/settings"): "settings.view",
    ("PUT", "/api/v1/admin/settings/{key}"): "settings.view",
    ("GET", "/api/v1/admin/rewards"): "settings.view",
    ("PUT", "/api/v1/admin/rewards/cashback/{service_key}"): "settings.view",
    ("GET", "/api/v1/admin/users/{user_id}/access"): "users.restrict",
    ("POST", "/api/v1/admin/users/{user_id}/restrict"): "users.restrict",
    ("POST", "/api/v1/admin/users/{user_id}/suspend"): "users.restrict",
    ("POST", "/api/v1/admin/users/{user_id}/reactivate"): "users.restrict",
    ("POST", "/api/v1/admin/users/{user_id}/close"): "users.reactivate.request",
    ("POST", "/api/v1/admin/users/{user_id}/revoke-sessions"): "users.restrict",
    # Business customers (Task B5)
    ("GET", "/api/v1/admin/businesses"): "business.view",
    ("GET", "/api/v1/admin/businesses/reasons"): "business.review",
    ("GET", "/api/v1/admin/businesses/{business_id}"): "business.view",
    ("GET", "/api/v1/admin/businesses/{business_id}/documents/{document_id}"): "business.review",
    ("POST", "/api/v1/admin/businesses/{business_id}/claim"): "business.review",
    ("POST", "/api/v1/admin/businesses/{business_id}/request-changes"): "business.review",
    ("POST", "/api/v1/admin/businesses/{business_id}/reject"): "business.review",
    ("POST", "/api/v1/admin/businesses/{business_id}/approve"): "business.approve",
    ("POST", "/api/v1/admin/businesses/{business_id}/officers/{officer_id}/screening"): (
        "business.review"
    ),
    ("POST", "/api/v1/admin/businesses/{business_id}/screening"): "business.review",
    ("POST", "/api/v1/admin/businesses/{business_id}/rescreen"): "business.review",
    ("POST", "/api/v1/admin/businesses/{business_id}/risk-rating"): "business.review",
    ("POST", "/api/v1/admin/businesses/{business_id}/suspend"): "business.suspend",
    ("POST", "/api/v1/admin/businesses/{business_id}/reactivate"): "business.suspend",
    ("POST", "/api/v1/admin/businesses/{business_id}/complete-review"): "business.approve",
    # AML Task 6b: holds, flags, notes, timeline
    ("GET", "/api/v1/admin/holds"): "payments.hold",
    ("POST", "/api/v1/admin/holds"): "payments.hold",
    ("GET", "/api/v1/admin/holds/{hold_ref}"): "payments.hold",
    ("POST", "/api/v1/admin/holds/{hold_ref}/release"): "payments.hold",
    ("POST", "/api/v1/admin/holds/{hold_ref}/block"): "payments.hold",
    ("GET", "/api/v1/admin/payment-reviews"): "payments.hold",
    ("POST", "/api/v1/admin/payment-reviews/{review_id}/end"): "payments.hold",
    ("GET", "/api/v1/admin/wallet-holds"): "funds.hold",
    ("POST", "/api/v1/admin/wallet-holds"): "funds.hold",
    ("DELETE", "/api/v1/admin/wallet-holds/{hold_id}"): "funds.hold",
    ("POST", "/api/v1/admin/transactions/{reference}/flag"): "payments.hold",
    ("POST", "/api/v1/admin/notes"): "tx.view",
    ("GET", "/api/v1/admin/notes"): "tx.view",
    ("GET", "/api/v1/admin/users/{user_id}/timeline"): "users.view",
    ("DELETE", "/api/v1/admin/users/{user_id}/business-name"): "users.edit",
    ("GET", "/api/v1/admin/users/{user_id}/cards"): "cards.read",
    ("POST", "/api/v1/admin/cards/{card_id}/compliance-freeze"): "cards.freeze",
    ("POST", "/api/v1/admin/cards/{card_id}/compliance-unfreeze"): "cards.freeze",
    ("POST", "/api/v1/admin/cards/{card_id}/unfund"): "funds.hold",
    ("GET", "/api/v1/admin/card-payment-reports"): "cards.read",
    ("PATCH", "/api/v1/admin/card-payment-reports/{report_id}"): "reports.resolve",
    ("GET", "/api/v1/admin/users/{user_id}/pockets"): "users.view",
    # AML Task 7: monitoring rules and alerts (compliance and super admin only)
    ("GET", "/api/v1/admin/aml/rules"): "aml.work",
    ("PUT", "/api/v1/admin/aml/rules/{code}"): "aml.rules.request",
    ("GET", "/api/v1/admin/aml/alerts"): "aml.work",
    ("GET", "/api/v1/admin/aml/alerts/{alert_id}"): "aml.work",
    ("PATCH", "/api/v1/admin/aml/alerts/{alert_id}"): "aml.work",
    ("GET", "/api/v1/admin/broadcasts"): "broadcasts.manage",
    ("POST", "/api/v1/admin/broadcasts"): "broadcasts.manage",
    ("GET", "/api/v1/admin/broadcasts/meta"): "broadcasts.manage",
    ("GET", "/api/v1/admin/broadcasts/reach"): "broadcasts.manage",
    ("GET", "/api/v1/admin/broadcasts/{broadcast_id}"): "broadcasts.manage",
    ("PATCH", "/api/v1/admin/broadcasts/{broadcast_id}"): "broadcasts.manage",
    ("POST", "/api/v1/admin/broadcasts/{broadcast_id}/test"): "broadcasts.manage",
    ("POST", "/api/v1/admin/broadcasts/{broadcast_id}/submit"): "broadcasts.manage",
    ("POST", "/api/v1/admin/broadcasts/{broadcast_id}/cancel"): "broadcasts.manage",
    ("POST", "/api/v1/admin/aml/alerts/{alert_id}/to-case"): "aml.work",
    # AML Task 10: watch list and screening (compliance and super admin only)
    ("GET", "/api/v1/admin/aml/watchlist"): "aml.work",
    ("POST", "/api/v1/admin/aml/watchlist"): "aml.rules.request",
    ("POST", "/api/v1/admin/aml/watchlist/{entry_id}/remove"): "aml.rules.request",
    ("GET", "/api/v1/admin/aml/screening"): "aml.work",
    ("GET", "/api/v1/admin/aml/screening/{result_id}"): "aml.work",
    ("POST", "/api/v1/admin/aml/screening/{result_id}/resolve"): "aml.work",
    ("GET", "/api/v1/admin/aml/cases"): "aml.work",
    ("POST", "/api/v1/admin/aml/cases"): "aml.work",
    ("GET", "/api/v1/admin/aml/cases/{case_id}"): "aml.work",
    ("PATCH", "/api/v1/admin/aml/cases/{case_id}"): "aml.work",
    ("POST", "/api/v1/admin/aml/cases/{case_id}/notes"): "aml.work",
    ("POST", "/api/v1/admin/aml/cases/{case_id}/links"): "aml.work",
    ("POST", "/api/v1/admin/aml/cases/{case_id}/attachments"): "aml.work",
    ("GET", "/api/v1/admin/aml/cases/{case_id}/attachments/{attachment_id}"): "aml.work",
    ("POST", "/api/v1/admin/aml/cases/{case_id}/suspicion"): "aml.work",
    ("POST", "/api/v1/admin/aml/cases/{case_id}/decision"): "aml.work",
    ("GET", "/api/v1/admin/aml/users/{user_id}/risk"): "aml.work",
    ("POST", "/api/v1/admin/aml/users/{user_id}/risk"): "aml.work",
    ("GET", "/api/v1/admin/aml/cases/{case_id}/str-export"): "aml.export",
    ("POST", "/api/v1/admin/aml/cases/{case_id}/str-filed"): "aml.export",
    ("GET", "/api/v1/admin/aml/reports/ctr"): "aml.export",
    ("GET", "/api/v1/admin/aml/reports/summary"): "aml.export",
}


def test_route_to_permission_table_is_pinned():
    actual = {
        (m, r.path): next(iter(_permission_of(r)))
        for m, r in _admin_routes()
        if _permission_of(r)
    }
    assert actual == GOLDEN


def test_declared_permissions_are_all_known_and_have_a_role_test():
    declared = set()
    for _m, r in _admin_routes():
        declared |= _permission_of(r)
    known = set().union(*PERMISSIONS.values())
    assert declared <= known | {"admins.manage"}
    assert declared <= set(REPRESENTATIVE), (
        f"add a representative call for: {sorted(declared - set(REPRESENTATIVE))}"
    )


U = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
# permission -> (method, path, json) that resolves to 404/400/422 when allowed
REPRESENTATIVE = {
    "aml.work": ("GET", f"{API}/aml/alerts?status=bogus", None),
    "broadcasts.manage": ("GET", f"{API}/broadcasts/meta", None),
    "aml.rules.request": ("PUT", f"{API}/aml/rules/NOPE", {"reason": "abc"}),
    "users.view": ("GET", f"{API}/users", None),
    "users.edit": ("PATCH", f"{API}/users/{U}", {"full_name": "Zed Zed"}),
    "tx.view": ("GET", f"{API}/transactions", None),
    "tx.requery": ("POST", f"{API}/transactions/NOPE/requery", None),
    "tx.export": ("GET", f"{API}/transactions/export?direction=bogus", None),
    "refund.trigger": ("POST", f"{API}/refunds/NOPE/trigger", {"reason": "abc"}),
    "anchor.view": ("GET", f"{API}/anchor/drifts", None),
    "anchor.retry": ("POST", f"{API}/anchor/drifts/{U}/acknowledge", {"note": "abc"}),
    "reports.view": ("GET", f"{API}/transfer-reports", None),
    "reports.resolve": ("POST", f"{API}/transfer-reports/{U}/resolve", {"resolution_note": "abc"}),
    "recall.decide": (
        "POST",
        f"{API}/transfer-reports/{U}/decision",
        {"resolution_code": "no_action", "note": "abc"},
    ),
    "audit.view": ("GET", f"{API}/audit-log/verify", None),
    "audit.view_own": ("GET", f"{API}/audit-log", None),
    "admins.manage": ("GET", f"{API}/admins", None),
    "approvals.view": ("GET", f"{API}/approvals", None),
    "approvals.view_own": ("GET", f"{API}/approvals/mine", None),
    "settings.view": ("GET", f"{API}/settings", None),
    "users.restrict": ("GET", f"{API}/users/{U}/access", None),
    "users.reactivate.request": ("POST", f"{API}/users/{U}/close", {"note": "abc"}),
    "business.view": ("GET", f"{API}/businesses?status=bogus", None),
    "business.review": ("POST", f"{API}/businesses/{U}/claim", None),
    "business.approve": ("POST", f"{API}/businesses/{U}/approve", {"note": "abc"}),
    "business.suspend": ("POST", f"{API}/businesses/{U}/reactivate", {"note": "abc"}),
    "payments.hold": ("GET", f"{API}/holds", None),
    "funds.hold": ("GET", f"{API}/wallet-holds", None),
    "cards.read": ("GET", f"{API}/users/{U}/cards", None),
    "cards.freeze": ("POST", f"{API}/cards/{U}/compliance-freeze", {"reason": "abc"}),
    "aml.export": ("GET", f"{API}/aml/reports/summary?month=bogus", None),
}


async def _as(client, db, login_admin, role, email="actor@x.com"):
    return await login_admin(email=email, role=role)


@pytest.mark.asyncio
@pytest.mark.parametrize("permission", sorted(REPRESENTATIVE))
@pytest.mark.parametrize("role", ROLES)
async def test_role_matrix(admin_ctx, login_admin, permission, role):
    client, db, _ = admin_ctx
    csrf = await _as(client, db, login_admin, role)
    method, path, body = REPRESENTATIVE[permission]
    r = await client.request(method, path, json=body, headers={"X-CSRF-Token": csrf})
    allowed = permission in PERMISSIONS[role]
    if allowed:
        assert r.status_code != 403 or r.json()["error"]["code"] != "ADMIN_FORBIDDEN", r.text
    else:
        assert r.status_code == 403, r.text
        err = r.json()["error"]
        assert err["code"] == "ADMIN_FORBIDDEN"
        assert err["details"] == {"permission": permission}


@pytest.mark.asyncio
async def test_support_cannot_trigger_refund(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(role=AdminRole.support)
    r = await client.post(f"{API}/refunds/NOPE/trigger", json={"reason": "abc"},
                          headers={"X-CSRF-Token": csrf})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "ADMIN_FORBIDDEN"
    assert r.json()["error"]["details"]["permission"] == "refund.trigger"


@pytest.mark.asyncio
async def test_unauthenticated_is_401_not_403(admin_ctx):
    client, _, _ = admin_ctx
    for _perm, (m, p, b) in REPRESENTATIVE.items():
        r = await client.request(m, p, json=b)
        assert r.status_code == 401, (m, p, r.text)


@pytest.mark.asyncio
async def test_denial_is_recorded_in_the_audit_log(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(role=AdminRole.finance)
    r = await client.get(f"{API}/users")
    assert r.status_code == 403
    db.expire_all()
    rows = db.query(AdminAuditLog).filter(AdminAuditLog.action == "admin.permission_denied").all()
    assert len(rows) == 1
    row = rows[0]
    assert row.actor_role == "finance" and row.target_type == "permission"
    assert row.target_id == "users.view"
    assert row.after == {"method": "GET", "path": f"{API}/users"}
    assert csrf  # session was valid; only the permission was missing


@pytest.mark.asyncio
async def test_me_returns_role_and_permissions(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    for role in ROLES:
        client.cookies.clear()
        await login_admin(email=f"{role.value}@x.com", role=role)
        r = await client.get(f"{API}/me")
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["admin"]["role"] == role.value
        assert data["admin"]["email"] == f"{role.value}@x.com"
        assert set(data["admin"]) == {"id", "email", "full_name", "role"}
        assert data["permissions"] == sorted(PERMISSIONS[role])
        assert data["mfa_enrolled"] is False  # 2FA lands in the next PR
    client.cookies.clear()
    assert (await client.get(f"{API}/me")).status_code == 401


@pytest.mark.asyncio
async def test_audit_log_view_own_for_roles_without_audit_view(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    sup_csrf = await login_admin(email="sup@x.com", role=AdminRole.support)
    # make support create two audit rows of their own (a denial and a user.view-like action)
    await client.get(f"{API}/audit-log")  # allowed (view_own): not audited
    await client.get(f"{API}/admins")  # denied: audited as support
    other = AdminUser(email="boss@x.com", password_hash=hash_password("pw"), full_name="Boss")
    db.add(other)
    db.commit()
    from app.services.admin_audit_service import AdminAuditService

    AdminAuditService.record(db, actor=other, action="user.update", target_type="user", target_id="x")
    db.commit()
    r = await client.get(f"{API}/audit-log")
    assert r.status_code == 200
    items = r.json()["data"]["items"]
    assert items and all(i["actor"]["email"] == "sup@x.com" for i in items)
    # asking for someone else's rows is ignored for view_own roles (still only their own)
    r = await client.get(f"{API}/audit-log", params={"actor": str(other.id)})
    assert all(i["actor"]["email"] == "sup@x.com" for i in r.json()["data"]["items"])
    assert sup_csrf


@pytest.mark.asyncio
async def test_compliance_sees_all_audit_rows(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin(email="c@x.com", role=AdminRole.compliance)
    from app.services.admin_audit_service import AdminAuditService

    other = AdminUser(email="boss@x.com", password_hash=hash_password("pw"), full_name="Boss")
    db.add(other)
    db.commit()
    AdminAuditService.record(db, actor=other, action="user.update", target_type="user", target_id="x")
    db.commit()
    r = await client.get(f"{API}/audit-log")
    assert {i["actor"]["email"] for i in r.json()["data"]["items"]} == {"boss@x.com"}


# --- admin management ------------------------------------------------------


@pytest.mark.asyncio
async def test_create_admin_and_list(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(role=AdminRole.superadmin)
    r = await client.post(
        f"{API}/admins",
        json={"email": "New.Person@Example.com", "full_name": "New Person", "role": "support",
              "password": ("x" * 16)},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 201, r.text
    data = r.json()["data"]
    assert data["email"] == "new.person@example.com" and data["role"] == "support"
    assert data["is_active"] is True
    assert "password" not in str(data) and "hash" not in str(data)
    new = db.query(AdminUser).filter_by(email="new.person@example.com").one()
    assert new.password_hash != ("x" * 16)

    row = db.query(AdminAuditLog).filter(AdminAuditLog.action == "admin.create").one()
    blob = str(row.before) + str(row.after) + str(row.reason)
    assert ("x" * 16) not in blob and "new.person@example.com" not in blob
    assert row.after["role"] == "support" and row.target_id == str(new.id)

    r = await client.get(f"{API}/admins")
    assert r.status_code == 200
    emails = [a["email"] for a in r.json()["data"]["items"]]
    assert set(emails) == {"ops@x.com", "new.person@example.com"}
    item = r.json()["data"]["items"][0]
    assert set(item) == {"id", "email", "full_name", "role", "is_active", "last_login_at", "created_at"}


@pytest.mark.asyncio
async def test_create_admin_validation(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    h = {"X-CSRF-Token": csrf}
    ok = {"email": "a@example.com", "full_name": "Aa Bb", "role": "support", "password": ("x" * 16)}
    assert (await client.post(f"{API}/admins", json={**ok, "password": "short"}, headers=h)).status_code == 422
    assert (await client.post(f"{API}/admins", json={**ok, "role": "root"}, headers=h)).status_code == 422
    assert (await client.post(f"{API}/admins", json=ok, headers=h)).status_code == 201
    r = await client.post(f"{API}/admins", json=ok, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "ADMIN_EMAIL_IN_USE"


@pytest.mark.asyncio
async def test_role_change_is_audited_and_effective_immediately(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    target = AdminUser(email="t@x.com", password_hash=hash_password("pw"), full_name="T",
                       role=AdminRole.support)
    db.add(target)
    db.commit()
    # A role change is a request now; a second super admin approves it.
    r = await client.patch(f"{API}/admins/{target.id}", json={"role": "finance", "reason": "moved teams"},
                           headers={"X-CSRF-Token": csrf})
    assert r.status_code == 202, r.text
    approval_id = r.json()["data"]["approval"]["id"]
    db.expire_all()
    assert db.get(AdminUser, target.id).role is AdminRole.support  # nothing changed yet
    checker = AdminUser(email="checker@x.com", password_hash=hash_password("pw"), full_name="C",
                        role=AdminRole.superadmin)
    db.add(checker)
    db.commit()
    from app.services.admin_approval_service import AdminApprovalService

    AdminApprovalService.approve(db, approver=checker, approval_id=uuid.UUID(approval_id))
    db.expire_all()
    assert db.get(AdminUser, target.id).role is AdminRole.finance
    row = db.query(AdminAuditLog).filter(AdminAuditLog.action == "admin.role_change").one()
    assert row.before == {"role": "support"} and row.after == {"role": "finance"}
    assert row.target_id == str(target.id) and row.approval_id == uuid.UUID(approval_id)
    assert row.actor_email == "checker@x.com"


@pytest.mark.asyncio
async def test_demoted_admin_loses_access_on_next_call(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin(email="x@x.com", role=AdminRole.superadmin)
    me = db.query(AdminUser).filter_by(email="x@x.com").one()
    assert (await client.get(f"{API}/admins")).status_code == 200
    me.role = AdminRole.support  # as if another super admin demoted them
    db.commit()
    assert (await client.get(f"{API}/admins")).status_code == 403


@pytest.mark.asyncio
async def test_admins_cannot_change_themselves(admin_ctx, login_admin):
    """Only super admins can manage admins, so the 'last super admin' can only be
    reached through a self change: refused outright (see the service-level test
    below for the guard itself)."""
    client, db, _ = admin_ctx
    csrf = await login_admin(email="only@x.com", role=AdminRole.superadmin)
    only = db.query(AdminUser).filter_by(email="only@x.com").one()
    for body in ({"is_active": False, "reason": "abc"}, {"role": "support", "reason": "abc"}):
        r = await client.patch(f"{API}/admins/{only.id}", json=body, headers={"X-CSRF-Token": csrf})
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "CANNOT_MODIFY_SELF"
    db.expire_all()
    assert db.get(AdminUser, only.id).role is AdminRole.superadmin and db.get(AdminUser, only.id).is_active


@pytest.mark.asyncio
async def test_patch_unknown_admin_and_empty_body(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    h = {"X-CSRF-Token": csrf}
    r = await client.patch(f"{API}/admins/{uuid.uuid4()}", json={"role": "support", "reason": "abc"}, headers=h)
    assert r.status_code == 404 and r.json()["error"]["code"] == "ADMIN_NOT_FOUND"
    t = AdminUser(email="t@x.com", password_hash="h", full_name="T", role=AdminRole.support)
    db.add(t)
    db.commit()
    r = await client.patch(f"{API}/admins/{t.id}", json={"reason": "abc"}, headers=h)
    assert r.status_code == 400 and r.json()["error"]["code"] == "NO_FIELDS"


@pytest.mark.asyncio
async def test_last_super_admin_guard_when_another_actor_acts(admin_ctx):
    """A pure service-level pin of the guard, independent of who is acting."""
    from app.services.admin_management_service import AdminManagementError, AdminManagementService

    _client, db, _ = admin_ctx
    a = AdminUser(email="a@x.com", password_hash="h", full_name="A", role=AdminRole.superadmin)
    b = AdminUser(email="b@x.com", password_hash="h", full_name="B", role=AdminRole.superadmin)
    actor = AdminUser(email="actor@x.com", password_hash="h", full_name="Act", role=AdminRole.compliance)
    db.add_all([a, b, actor])
    db.commit()
    svc = AdminManagementService(db)
    svc.update(actor=actor, admin_id=a.id, role=AdminRole.support, is_active=None, reason="r")  # b remains
    with pytest.raises(AdminManagementError) as ei:
        svc.update(actor=actor, admin_id=b.id, role=None, is_active=False, reason="r")
    assert ei.value.code == "LAST_SUPERADMIN"
    with pytest.raises(AdminManagementError) as ei:
        svc.update(actor=actor, admin_id=b.id, role=AdminRole.finance, is_active=None, reason="r")
    assert ei.value.code == "LAST_SUPERADMIN"


@pytest.mark.asyncio
async def test_finance_does_not_see_customer_contact_details(admin_ctx, login_admin):
    """tx.view and anchor.view are wider than users.view: finance must get null
    email/phone, support (who holds users.view) the real values."""
    from decimal import Decimal

    from app.db.models._enums import TransactionStatus, TransactionType
    from app.db.models.transaction import Transaction
    from app.db.models.user import User

    client, db, _ = admin_ctx
    u = User(email="cust@example.com", phone="+2348030000000", full_name="Ada C", password_hash="x")
    db.add(u)
    db.commit()
    tx = Transaction(
        user_id=u.id, reference="TX-PII-1", type=TransactionType.airtime,
        status=TransactionStatus.success, amount=Decimal("100.00"), fee=Decimal("0.00"), meta={},
    )
    db.add(tx)
    db.commit()
    await login_admin(email="fin@x.com", role=AdminRole.finance)
    r = await client.get(f"{API}/transactions/TX-PII-1")
    assert r.status_code == 200, r.text
    user = r.json()["data"]["user"]
    assert user["email"] is None and user["phone"] is None and user["full_name"] == "Ada C"
    assert "cust@example.com" not in r.text and "+2348030000000" not in r.text
    client.cookies.clear()
    await login_admin(email="sup@x.com", role=AdminRole.support)
    r = await client.get(f"{API}/transactions/TX-PII-1")
    assert r.json()["data"]["user"]["email"] == "cust@example.com"


@pytest.mark.asyncio
async def test_denial_audit_rows_are_throttled_per_admin(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin(email="spam@x.com", role=AdminRole.support)
    for _ in range(12):
        assert (await client.get(f"{API}/admins")).status_code == 403  # always denied
    rows = db.query(AdminAuditLog).filter(AdminAuditLog.action == "admin.permission_denied").all()
    # 5 normal rows plus one "throttled" marker; the other 6 calls wrote nothing
    assert len(rows) == 6
    assert sum(1 for r in rows if (r.after or {}).get("throttled")) == 1
    # a different permission is a new key: its first denial is always on record
    assert (await client.get(f"{API}/audit-log/verify")).status_code == 403
    assert db.query(AdminAuditLog).filter(AdminAuditLog.target_id == "audit.view").count() == 1


@pytest.mark.asyncio
async def test_superadmin_cannot_be_created_or_promoted_by_one_person(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    h = {"X-CSRF-Token": csrf}
    r = await client.post(
        f"{API}/admins",
        json={"email": "n@example.com", "full_name": "Nn Nn", "role": "superadmin",
              "password": ("x" * 16)},
        headers=h,
    )
    assert r.status_code == 202 and r.json()["data"]["approval_required"] is True
    assert db.query(AdminUser).filter_by(email="n@example.com").first() is None  # not created yet
    target = AdminUser(email="t@x.com", password_hash="h", full_name="T", role=AdminRole.support)
    db.add(target)
    db.commit()
    r = await client.patch(
        f"{API}/admins/{target.id}", json={"role": "superadmin", "reason": "promote me"}, headers=h
    )
    assert r.status_code == 202  # a request, not a promotion
    assert db.get(AdminUser, target.id).role is AdminRole.support
    # the service itself still refuses a promotion that did not come through approval
    from app.services.admin_management_service import AdminManagementError, AdminManagementService

    boss = db.query(AdminUser).filter_by(email="boss@x.com").one()
    with pytest.raises(AdminManagementError) as ei:
        AdminManagementService(db).update(
            actor=boss, admin_id=target.id, role=AdminRole.superadmin, is_active=None, reason="x"
        )
    assert ei.value.code == "SUPERADMIN_NEEDS_APPROVAL"
    # switching a deactivated super admin back on is the same escalation
    old = AdminUser(email="old@x.com", password_hash="h", full_name="Old",
                    role=AdminRole.superadmin, is_active=False)
    db.add(old)
    db.commit()
    r = await client.patch(
        f"{API}/admins/{old.id}", json={"is_active": True, "reason": "bring back"}, headers=h
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "SUPERADMIN_NEEDS_APPROVAL"
    assert db.get(AdminUser, old.id).is_active is False


@pytest.mark.asyncio
async def test_admin_email_is_unique_ignoring_case(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    db.add(AdminUser(email="Mixed@Example.com", password_hash="h", full_name="M", role=AdminRole.support))
    db.commit()
    r = await client.post(
        f"{API}/admins",
        json={"email": "mixed@example.com", "full_name": "Dup Dup", "role": "support",
              "password": ("x" * 16)},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "ADMIN_EMAIL_IN_USE"


@pytest.mark.asyncio
async def test_too_short_password_is_not_echoed_in_the_422(admin_ctx, login_admin):
    client, _db, _ = admin_ctx
    csrf = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    r = await client.post(
        f"{API}/admins",
        json={"email": "p@example.com", "full_name": "Pp Pp", "role": "support",
              "password": ("x" * 9)},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 422
    assert ("x" * 9) not in r.text


def test_roles_that_see_all_approvals_also_see_their_own():
    """``GET /approvals/mine`` must work for everyone who can open the inbox (a
    finance admin who requests a change has to find it again)."""
    from app.services.admin_permissions import PERMISSIONS

    for role, perms in PERMISSIONS.items():
        if "approvals.view" in perms:
            assert "approvals.view_own" in perms, role
