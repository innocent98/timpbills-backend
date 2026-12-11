"""Admin AML reporting routes (AML plan 4.5, Task 11)."""

from uuid import uuid4

import pytest

from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.user import KycLevel, User
from app.services.aml.case_service import CaseService

API = "/api/v1/admin/aml"


def _h(csrf):
    return {"X-CSRF-Token": csrf}


def _case(db, admin_email):
    u = User(
        email=f"{uuid4().hex[:6]}@example.com",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Report Subject",
        password_hash="x",
        kyc_level=KycLevel.tier_2,
    )
    db.add(u)
    db.commit()
    admin = db.query(AdminUser).filter_by(email=admin_email).one()
    case = CaseService.open(db, actor=admin, user_id=u.id, source="manual", note="why")
    db.commit()
    return case


@pytest.mark.asyncio
async def test_export_is_audited_and_needs_permission(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="comp@x.com", role=AdminRole.compliance)
    case = _case(db, "comp@x.com")

    r = await client.get(f"{API}/cases/{case.id}/str-export", headers=_h(csrf))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["case"]["case_number"] == case.case_number
    r = await client.get(f"{API}/cases/{case.id}/str-export?format=html", headers=_h(csrf))
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "default-src 'none'" in r.headers["content-security-policy"]
    assert db.query(AdminAuditLog).filter_by(action="case.str_export").count() == 2

    for path in ("/reports/ctr?from=2026-12-01&to=2026-12-31", "/reports/summary?month=2026-12"):
        r = await client.get(f"{API}{path}", headers=_h(csrf))
        assert r.status_code == 200, r.text
    assert db.query(AdminAuditLog).filter_by(action="aml.ctr_export").count() == 1
    assert db.query(AdminAuditLog).filter_by(action="aml.summary_view").count() == 1
    r = await client.get(f"{API}/reports/summary?month=december", headers=_h(csrf))
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_MONTH"


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [AdminRole.support, AdminRole.finance])
async def test_reports_refused_without_aml_export(admin_ctx, login_admin, role):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="x@x.com", role=role)
    fake = uuid4()
    for method, path, body in (
        ("GET", f"/cases/{fake}/str-export", None),
        ("POST", f"/cases/{fake}/str-filed", {"str_reference": "GOAML-1"}),
        ("GET", "/reports/ctr?from=2026-12-01&to=2026-12-31", None),
        ("GET", "/reports/summary?month=2026-12", None),
    ):
        r = await client.request(method, f"{API}{path}", json=body, headers=_h(csrf))
        assert r.status_code == 403, (path, r.text)
        assert r.json()["error"]["code"] == "ADMIN_FORBIDDEN"
