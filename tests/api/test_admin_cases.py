"""Admin AML case routes (AML plan 4.4, Task 8)."""

from uuid import uuid4

import pytest

from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole
from app.db.models.aml_case import AmlCase, AmlCaseAttachment
from app.db.models.user import KycLevel, User

API = "/api/v1/admin/aml"
PDF = b"%PDF-1.4\n" + b"0" * 200


def _h(csrf):
    return {"X-CSRF-Token": csrf}


def _customer(db):
    u = User(
        email=f"{uuid4().hex[:6]}@example.com",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Case Subject",
        password_hash="x",
        kyc_level=KycLevel.tier_2,
    )
    db.add(u)
    db.commit()
    return u


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [AdminRole.support, AdminRole.finance])
async def test_support_has_no_case_access(admin_ctx, login_admin, role):
    client, db, _ = admin_ctx
    user = _customer(db)
    csrf = await login_admin(email="x@x.com", role=role)
    fake = uuid4()
    calls = [
        ("GET", f"{API}/cases", None),
        ("POST", f"{API}/cases", {"user_id": str(user.id), "source": "manual"}),
        ("GET", f"{API}/cases/{fake}", None),
        ("POST", f"{API}/cases/{fake}/notes", {"body": "hello"}),
        ("POST", f"{API}/cases/{fake}/decision", {"decision": "clear", "reason": "x" * 20}),
        ("GET", f"{API}/cases/{fake}/attachments/{fake}", None),
        ("GET", f"{API}/users/{user.id}/risk", None),
        ("POST", f"{API}/users/{user.id}/risk", {"rating": "high", "reason": "x" * 20}),
    ]
    for method, path, body in calls:
        r = await client.request(method, path, json=body, headers=_h(csrf))
        assert r.status_code == 403, (method, path, r.text)
        assert r.json()["error"]["code"] == "ADMIN_FORBIDDEN"
    # Nor through the generic notes route.
    r = await client.get(
        "/api/v1/admin/notes",
        params={"target_type": "case", "target_id": str(fake)},
        headers=_h(csrf),
    )
    assert r.status_code == 403
    assert db.query(AmlCase).count() == 0


@pytest.mark.asyncio
async def test_case_journey(admin_ctx, login_admin, monkeypatch):
    from app.services import user_access_service as uas_mod

    monkeypatch.setattr(uas_mod, "enqueue_anchor_freeze_sync", lambda uid: None)
    monkeypatch.setattr(uas_mod, "enqueue_card_freeze_sync", lambda uid: None)
    monkeypatch.setattr(uas_mod, "notify_access_change", lambda u, s: None)
    client, db, _ = admin_ctx
    user = _customer(db)
    csrf = await login_admin(email="comp@x.com", role=AdminRole.compliance)

    r = await client.post(
        f"{API}/cases",
        json={"user_id": str(user.id), "source": "manual", "note": "opened by hand"},
        headers=_h(csrf),
    )
    assert r.status_code == 201, r.text
    case = r.json()["data"]
    assert case["case_number"].startswith("AML-") and case["status"] == "open"
    cid = case["id"]

    r = await client.get(f"{API}/cases/{cid}", headers=_h(csrf))
    assert r.status_code == 200 and r.json()["data"]["notes"][0]["body"] == "opened by hand"
    assert db.query(AdminAuditLog).filter_by(action="case.view").count() == 1

    r = await client.post(
        f"{API}/cases/{cid}/attachments",
        files={"file": ("letter.pdf", PDF, "application/pdf")},
        headers=_h(csrf),
    )
    assert r.status_code == 201, r.text
    aid = r.json()["data"]["id"]
    r = await client.post(
        f"{API}/cases/{cid}/attachments",
        files={"file": ("x.png", b"not an image", "image/png")},
        headers=_h(csrf),
    )
    assert r.status_code == 415 and r.json()["error"]["code"] == "ATTACHMENT_TYPE_NOT_ALLOWED"

    r = await client.get(f"{API}/cases/{cid}/attachments/{aid}", headers=_h(csrf))
    assert r.status_code == 200 and r.content == PDF
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["content-disposition"] == 'attachment; filename="letter.pdf"'
    assert db.query(AdminAuditLog).filter_by(action="case.attachment_download").count() == 1

    r = await client.post(
        f"{API}/cases/{cid}/decision", json={"decision": "clear", "reason": ""}, headers=_h(csrf)
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "DECISION_REASON_REQUIRED"

    r = await client.post(
        f"{API}/cases/{cid}/decision",
        json={"decision": "restrict", "reason": "Funds routed through new accounts"},
        headers=_h(csrf),
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["access"] == "restricted"
    assert r.json()["data"]["case"]["status"] == "closed"
    db.expire_all()
    assert db.get(User, user.id).access_state.value == "restricted"
    assert db.query(AmlCaseAttachment).count() == 1


@pytest.mark.asyncio
async def test_risk_lowering_is_202(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    user = _customer(db)
    csrf = await login_admin(email="comp@x.com", role=AdminRole.compliance)
    r = await client.post(
        f"{API}/users/{user.id}/risk",
        json={"rating": "high", "reason": "PEP relative found"},
        headers=_h(csrf),
    )
    assert r.status_code == 200 and r.json()["data"]["aml_risk_rating"] == "high"
    r = await client.post(
        f"{API}/users/{user.id}/risk",
        json={"rating": "medium", "reason": "Relationship ended"},
        headers=_h(csrf),
    )
    assert r.status_code == 202, r.text
    assert r.json()["data"]["approval"]["action_type"] == "user.risk_lower"
    r = await client.get(f"{API}/users/{user.id}/risk", headers=_h(csrf))
    body = r.json()["data"]
    assert body["aml_risk_rating"] == "high" and len(body["history"]) == 1


@pytest.mark.asyncio
async def test_oversized_upload_refused_before_the_route(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="comp@x.com", role=AdminRole.compliance)
    r = await client.post(
        f"{API}/cases/{uuid4()}/attachments",
        files={"file": ("big.pdf", PDF + b"0" * (7 * 1024 * 1024), "application/pdf")},
        headers=_h(csrf),
    )
    assert r.status_code == 413
    assert r.json()["error"] == {
        "code": "ATTACHMENT_TOO_LARGE",
        "message": "The file is larger than 5 MB.",
        "details": None,
    }


@pytest.mark.asyncio
async def test_generic_case_note_goes_on_the_case_timeline(admin_ctx, login_admin):
    from app.db.models.aml_case import AmlCaseEvent
    from app.services.aml.case_service import CaseService

    client, db, _ = admin_ctx
    csrf = await login_admin(email="comp@x.com", role=AdminRole.compliance)
    from app.db.models.admin_user import AdminUser

    comp = db.query(AdminUser).filter_by(email="comp@x.com").one()
    case = CaseService.open(db, actor=comp, user_id=_customer(db).id, source="manual")
    db.commit()
    r = await client.post(
        "/api/v1/admin/notes",
        json={"target_type": "case", "target_id": str(case.id), "body": "seen the file"},
        headers=_h(csrf),
    )
    assert r.status_code == 201, r.text
    assert db.query(AmlCaseEvent).filter_by(case_id=case.id, kind="note").count() == 1
    assert db.query(AdminAuditLog).filter_by(action="case.note").count() == 1
