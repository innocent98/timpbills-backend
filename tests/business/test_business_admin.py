"""Task B5: compliance review API and permissions for business customers.

Review Focus 4 (officer identity numbers never leave as more than a mask) and
the tipping off rule (customer text never mentions screening or AML).
Placeholder identity numbers only.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi.routing import APIRoute

from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.app_setting import AppSetting
from app.db.models.business import Business
from app.db.models.business_document import BusinessDocument
from app.db.models.business_officer import BusinessOfficer
from app.db.models.business_verification_event import BusinessVerificationEvent
from app.integrations.anchor.fake_business import reset_fake_business_anchor
from app.main import app
from app.services import business_admin_service as bas
from app.services.admin_approval_service import AdminApprovalService
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_permissions import PERMISSIONS
from app.services.business_admin_service import (
    APPROVED_REASON,
    BusinessAdminService,
    add_business_days,
)
from app.services.business_review_reasons import (
    CHANGE_REASONS,
    REJECT_REASONS,
    REJECTED_MESSAGE,
)
from app.services.business_service import BusinessError, BusinessService
from app.workers.tasks.business_tasks import run_kyb_send
from tests.api.test_admin_permissions import _permission_of
from tests.business._factories import (
    OWNER2_BVN,
    OWNER_BVN,
    PLACEHOLDER_ID_NUMBER,
    PLACEHOLDER_NIN,
    business_payload,
)
from tests.business.test_business_kyb import FILE_DOCS, PDF, _ready

API = "/api/v1/admin/businesses"
CSRF = {"X-CSRF-Token": "csrf-test-token"}
S, C, U, F = AdminRole.superadmin, AdminRole.compliance, AdminRole.support, AdminRole.finance


def _on(db, key="business_enabled", value="true"):
    db.merge(AppSetting(key=key, value=value))
    db.commit()


@pytest.fixture
def queued(monkeypatch):
    """Capture the send to Anchor instead of queueing it."""
    calls: list[tuple[uuid.UUID, uuid.UUID | None]] = []

    def _enqueue(business_id, admin_id):
        calls.append((business_id, admin_id))
        return True

    monkeypatch.setattr(bas, "enqueue_kyb_send", _enqueue)
    return calls


@pytest.fixture
def fake():
    return reset_fake_business_anchor()


def _event(db, b, to_status, *, from_status=None, at=None, admin_id=None, reason=None):
    e = BusinessVerificationEvent(
        business_id=b.id,
        from_status=from_status,
        to_status=to_status,
        actor_type="admin" if admin_id else "user",
        actor_admin_id=admin_id,
        reason_code=reason,
    )
    if at is not None:
        e.created_at = at
    db.add(e)
    db.commit()
    return e


def _claimed(db, b, *, approved: bool = False, at=None):
    """The claim event that opens a review round (and, optionally, the
    approval in it), as the API would write them."""
    start = at or datetime.now(UTC) - timedelta(minutes=5)
    _event(db, b, "in_review", from_status="submitted", reason="claimed", at=start)
    if approved:
        _event(
            db,
            b,
            "in_review",
            from_status="in_review",
            reason=APPROVED_REASON,
            at=start + timedelta(minutes=1),
        )


def _admin(db, email: str, role: AdminRole) -> AdminUser:
    a = AdminUser(email=email, password_hash="x", full_name="Placeholder", role=role)
    db.add(a)
    db.commit()
    db.refresh(a)
    return a


def _audit_actions(db) -> list[str]:
    db.expire_all()
    return [r.action for r in db.query(AdminAuditLog).order_by(AdminAuditLog.id)]


# ── permissions ──────────────────────────────────────────────────────────


def test_every_business_admin_route_has_permission():
    """The AML route sweep, narrowed: each business admin route declares a
    ``business.*`` permission, and each write needs the CSRF check."""
    from app.api.deps import require_admin_csrf

    def _has(dep, target) -> bool:
        return dep.call is target or any(_has(d, target) for d in dep.dependencies)

    seen = 0
    for r in app.routes:
        if not isinstance(r, APIRoute) or not r.path.startswith(API):
            continue
        seen += 1
        perms = _permission_of(r)
        assert perms and all(p.startswith("business.") for p in perms), (r.path, perms)
        if r.methods & {"POST", "PUT", "PATCH", "DELETE"}:
            assert _has(r.dependant, require_admin_csrf), r.path
    assert seen == 15


def test_business_permission_matrix():
    P = PERMISSIONS
    assert "business.view" in P[U] and "business.review" not in P[U]
    assert not any(p.startswith("business.") for p in P[F])
    assert {"business.view", "business.review", "business.approve"} <= P[C]
    assert "business.approve_pep" not in P[C]  # compliance needs a second approver
    assert {"business.approve_pep.request", "business.approve_pep.approve"} <= P[C]
    assert {"business.approve_pep", "business.approve_pep.approve"} <= P[S]


async def test_support_and_finance_refused_writes(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    b = _ready(db, status="submitted")
    await login_admin(email="sup@x.com", role=U)
    r = await client.post(f"{API}/{b.id}/claim", headers=CSRF)
    assert r.status_code == 403
    assert r.json()["error"]["details"] == {"permission": "business.review"}
    client.cookies.clear()
    await login_admin(email="fin@x.com", role=F)
    r = await client.get(API)
    assert r.status_code == 403
    assert r.json()["error"]["details"] == {"permission": "business.view"}


# ── queue and detail ─────────────────────────────────────────────────────


async def test_queue_clock_claim_and_filters(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    b = _ready(db, status="submitted")
    monday = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
    _event(db, b, "submitted", from_status="draft", at=monday)
    await login_admin(role=C)
    r = await client.get(API, params={"status": "submitted"})
    assert r.status_code == 200, r.text
    item = r.json()["data"]["items"][0]
    assert item["id"] == str(b.id) and item["claimed_by"] is None
    # medium risk: 3 business days
    assert item["review_due_at"] == add_business_days(monday, 3).isoformat()
    assert item["overdue"] is True and item["has_pep_officer"] is False
    assert (await client.get(API, params={"overdue": "true"})).json()["data"]["total"] == 1
    assert (await client.get(API, params={"risk": "high"})).json()["data"]["total"] == 0
    assert (await client.get(API, params={"status": "bogus"})).status_code == 400

    r = await client.post(f"{API}/{b.id}/claim", json={"note": "mine"}, headers=CSRF)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "in_review"
    assert data["review"]["claimed_by"]["email"] == "ops@x.com"
    assert (await client.post(f"{API}/{b.id}/claim", headers=CSRF)).json()["error"][
        "code"
    ] == "BUSINESS_NOT_SUBMITTED"


def test_business_days_skip_weekends():
    friday = datetime(2026, 12, 11, 17, 0, tzinfo=UTC)
    assert add_business_days(friday, 1) == datetime(2026, 12, 14, 17, 0, tzinfo=UTC)
    assert add_business_days(friday, 3).weekday() == 2


async def test_detail_view_is_audited(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    b = _ready(db)
    await login_admin(role=S)
    r = await client.get(f"{API}/{b.id}")
    assert r.status_code == 200, r.text
    assert _audit_actions(db)[-1] == "business.view"
    assert (await client.get(f"{API}/{uuid.uuid4()}")).status_code == 404


async def test_support_cannot_see_screening(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    b = _ready(db)
    o = db.query(BusinessOfficer).filter_by(business_id=b.id).first()
    o.screening, o.is_pep = "cleared_by_compliance", True
    b.risk_reasons = ["pep_officer"]
    db.commit()
    _event(db, b, "in_review", from_status="in_review", reason="screening_decision")
    _event(db, b, "in_review", from_status="submitted", reason="claimed")
    await login_admin(email="sup@x.com", role=U)
    data = (await client.get(f"{API}/{b.id}")).json()["data"]
    for officer in data["officers"]:
        assert not {"screening", "is_pep", "identity_check"} & set(officer)
    assert "risk_reasons" not in data and "has_pep_officer" not in data
    assert all("note" not in e for e in data["events"])
    assert "screening_decision" not in {e["reason_code"] for e in data["events"]}
    item = (await client.get(API)).json()["data"]["items"][0]
    assert "has_pep_officer" not in item
    doc = db.query(BusinessDocument).filter_by(business_id=b.id, doc_type="FORM_CAC_2").one()
    r = await client.get(f"{API}/{b.id}/documents/{doc.id}")
    assert r.status_code == 403
    assert r.json()["error"]["details"] == {"permission": "business.review"}

    client.cookies.clear()
    await login_admin(email="comp@x.com", role=C)
    data = (await client.get(f"{API}/{b.id}")).json()["data"]
    assert {o["screening"] for o in data["officers"]} >= {"cleared_by_compliance"}
    assert data["risk_reasons"] == ["pep_officer"] and data["has_pep_officer"] is True


async def test_admin_never_sees_full_officer_ids(admin_ctx, login_admin, queued):
    client, db, _ = admin_ctx
    b = _ready(db)
    o = db.query(BusinessOfficer).filter_by(business_id=b.id).first()
    o.set_nin(PLACEHOLDER_NIN)
    o.screening = "possible_match"
    db.commit()
    await login_admin(role=S)
    texts = [(await client.get(f"{API}/{b.id}")).text, (await client.get(API)).text]
    r = await client.post(
        f"{API}/{b.id}/officers/{o.id}/screening",
        json={"decision": "pep", "note": "known official"},
        headers=CSRF,
    )
    texts.append(r.text)
    _on(db)
    texts.append(
        (await client.post(f"{API}/{b.id}/approve", json={"note": "ok"}, headers=CSRF)).text
    )
    db.expire_all()
    texts += [
        json.dumps([row.before, row.after, row.reason]) for row in db.query(AdminAuditLog).all()
    ]
    for full in (OWNER_BVN, OWNER2_BVN, PLACEHOLDER_NIN, PLACEHOLDER_ID_NUMBER):
        assert all(full not in t for t in texts), full
    detail = json.loads(texts[0])["data"]
    assert {x["bvn"] for x in detail["officers"]} == {
        f"****{OWNER_BVN[-4:]}",
        f"****{OWNER2_BVN[-4:]}",
    }
    assert any(x["nin"] == f"****{PLACEHOLDER_NIN[-4:]}" for x in detail["officers"])
    assert all(x["id_number"] == f"****{PLACEHOLDER_ID_NUMBER[-4:]}" for x in detail["officers"])


# ── documents ────────────────────────────────────────────────────────────


async def test_document_download_audited(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    b = _ready(db)
    doc = db.query(BusinessDocument).filter_by(business_id=b.id, doc_type="FORM_CAC_2").one()
    await login_admin(role=C)
    r = await client.get(f"{API}/{b.id}/documents/{doc.id}")
    assert r.status_code == 200, r.text
    assert r.content == PDF
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["content-disposition"].startswith("attachment;")
    db.expire_all()
    row = db.query(AdminAuditLog).filter_by(action="business.document_download").one()
    assert row.target_type == "business_document" and row.target_id == str(doc.id)
    assert row.after["doc_type"] == "FORM_CAC_2" and row.actor_role == "compliance"

    # No audit row, no bytes.
    with patch.object(AdminAuditService, "record", side_effect=RuntimeError("audit down")):
        with pytest.raises(RuntimeError):
            await client.get(f"{API}/{b.id}/documents/{doc.id}")
    # Another business's id, or a text document, is not served.
    other = _ready(db, owner_bvn="22200000099")
    assert (await client.get(f"{API}/{other.id}/documents/{doc.id}")).status_code == 404
    text_doc = db.query(BusinessDocument).filter_by(business_id=b.id, doc_type="RC_NUMBER").one()
    r = await client.get(f"{API}/{b.id}/documents/{text_doc.id}")
    assert r.json()["error"]["code"] == "DOCUMENT_HAS_NO_FILE"


# ── request changes, reject ──────────────────────────────────────────────


_FORBIDDEN_WORDS = re.compile(
    r"screen|sanction|\bpep\b|politic|aml|launder|alert|\bcase\b|investigat|watch ?list|fraud|terror",
    re.IGNORECASE,
)
_DASHES = re.compile(r"[-‐-―]")


def test_rejection_text_has_no_aml_words():
    texts = [*CHANGE_REASONS.values(), REJECTED_MESSAGE]
    for t in texts:
        assert not _FORBIDDEN_WORDS.search(t), t
        assert not _DASHES.search(t), t
    # The internal reject codes never reach the customer (asserted on the
    # view below); the change reason codes are shown as codes, so keep them
    # neutral too.
    assert not any(_FORBIDDEN_WORDS.search(c) for c in CHANGE_REASONS)
    assert "screening_match" in REJECT_REASONS


async def test_reject_shows_only_neutral_text_and_starts_cooldown(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    b = _ready(db)
    await login_admin(role=C)
    r = await client.post(
        f"{API}/{b.id}/reject",
        json={"reason_code": "screening_match", "note": "confirmed sanctions hit"},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "rejected"
    owner = db.get(Business, b.id).owner_user_id
    from app.db.models.user import User

    user = db.get(User, owner)
    view = BusinessService(db).view(db.get(Business, b.id), None)
    assert view["review_reasons"] == [
        {"code": "BUSINESS_NOT_APPROVED", "message": REJECTED_MESSAGE}
    ]
    blob = json.dumps(view)
    assert not _FORBIDDEN_WORDS.search(blob.replace("businesses", "")), blob
    from app.schemas.business import BusinessCreate

    with pytest.raises(BusinessError) as e:
        BusinessService(db).create(user, BusinessCreate(**business_payload()))
    assert e.value.code == "BUSINESS_COOLDOWN"
    unknown = await client.post(
        f"{API}/{b.id}/reject", json={"reason_code": "nope", "note": "abc"}, headers=CSRF
    )
    assert unknown.status_code == 422


async def test_request_changes_reasons_reach_customer_and_clear_on_resubmit(
    admin_ctx,
    login_admin,
):
    client, db, _ = admin_ctx
    b = _ready(db)
    await login_admin(role=C)
    bad = await client.post(
        f"{API}/{b.id}/request-changes",
        json={"reasons": ["SCREENING"], "note": "x y z"},
        headers=CSRF,
    )
    assert bad.json()["error"]["code"] == "REASON_UNKNOWN"
    r = await client.post(
        f"{API}/{b.id}/request-changes",
        json={"reasons": ["DOCUMENT_NOT_ACCEPTED", "ADDRESS_DETAILS"], "note": "internal only"},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "changes_requested"
    assert [x["code"] for x in data["review"]["customer_reasons"]] == [
        "DOCUMENT_NOT_ACCEPTED",
        "ADDRESS_DETAILS",
    ]
    db.expire_all()
    b = db.get(Business, b.id)
    view = BusinessService(db).view(b, None)
    assert view["review_reasons"][0]["message"] == CHANGE_REASONS["DOCUMENT_NOT_ACCEPTED"]
    assert "internal only" not in json.dumps(view)

    from app.db.models.user import User

    owner = db.get(User, b.owner_user_id)
    required = [*FILE_DOCS, "RC_NUMBER", "TIN"]
    b = BusinessService(db).submit(owner, b.id, required)
    assert b.status == "submitted" and b.review_reason_codes == []


async def test_writes_refused_while_send_runs(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    b = _ready(db)
    b.kyb_send_started_at = datetime.now(UTC)
    db.commit()
    await login_admin(role=C)
    for path, body in (
        ("request-changes", {"reasons": ["OTHER_DETAILS"], "note": "abc"}),
        ("reject", {"reason_code": "other", "note": "abc"}),
    ):
        r = await client.post(f"{API}/{b.id}/{path}", json=body, headers=CSRF)
        assert r.json()["error"]["code"] == "BUSINESS_SEND_IN_PROGRESS", path


# ── approve ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("screening", "possible_match", "BUSINESS_SCREENING_OPEN"),
        ("screening", "confirmed_match", "BUSINESS_SCREENING_OPEN"),
        ("identity_check", "mismatch", "BUSINESS_IDENTITY_NOT_MATCHED"),
    ],
)
async def test_approve_blocked_with_open_match(
    admin_ctx,
    login_admin,
    queued,
    field,
    value,
    code,
):
    client, db, _ = admin_ctx
    _on(db)
    b = _ready(db)
    o = db.query(BusinessOfficer).filter_by(business_id=b.id).first()
    setattr(o, field, value)
    db.commit()
    await login_admin(role=S)
    r = await client.post(f"{API}/{b.id}/approve", json={"note": "looks fine"}, headers=CSRF)
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == code
    assert r.json()["error"]["details"]["officer_ids"] == [str(o.id)]
    assert queued == []
    assert "business.approve" not in _audit_actions(db)


async def test_approve_refused_when_switched_off_or_not_claimed(
    admin_ctx,
    login_admin,
    queued,
):
    client, db, _ = admin_ctx
    b = _ready(db, status="submitted")
    await login_admin(role=S)
    r = await client.post(f"{API}/{b.id}/approve", json={"note": "abc"}, headers=CSRF)
    assert r.json()["error"]["code"] == "FEATURE_DISABLED"
    _on(db)
    r = await client.post(f"{API}/{b.id}/approve", json={"note": "abc"}, headers=CSRF)
    assert r.json()["error"]["code"] == "BUSINESS_NOT_IN_REVIEW"
    assert queued == []


async def test_approve_records_then_queues_send_and_task_sends(
    admin_ctx,
    login_admin,
    queued,
    fake,
):
    """No lock across Anchor: the request only records and queues; the task
    does the send and moves the state."""
    client, db, _ = admin_ctx
    _on(db)
    b = _ready(db)
    _claimed(db, b)
    await login_admin(role=C)
    r = await client.post(f"{API}/{b.id}/approve", json={"note": "all good"}, headers=CSRF)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["outcome"] == "kyb_send_queued" and data["kyb_send_queued"] is True
    assert data["business"]["status"] == "in_review"
    assert data["business"]["review"]["approved"]["by"]["email"] == "ops@x.com"
    admin = db.query(AdminUser).filter_by(email="ops@x.com").one()
    assert queued == [(b.id, admin.id)]
    assert _audit_actions(db)[-1] == "business.approve"

    outcome = await run_kyb_send(db, b.id, admin.id)
    assert outcome == "sent"
    db.expire_all()
    b = db.get(Business, b.id)
    # The fake answers at once; Task B7 then opens the account.
    assert b.status in ("kyb_submitted", "verified", "active") and b.anchor_customer_id
    moved = (
        db.query(BusinessVerificationEvent)
        .filter_by(business_id=b.id, to_status="kyb_submitted")
        .one()
    )
    assert moved.actor_admin_id == admin.id
    # A second run finds nothing to do.
    assert (await run_kyb_send(db, b.id, admin.id)).startswith("not_ready")


async def test_send_task_disabled_and_reenter_sets_neutral_reason(db_session, fake):
    b = _ready(db_session, outcome="reenter_information")
    _claimed(db_session, b, approved=True)
    assert await run_kyb_send(db_session, b.id) == "disabled"
    _on(db_session)
    assert await run_kyb_send(db_session, b.id) == "sent"
    db_session.expire_all()
    b = db_session.get(Business, b.id)
    assert b.status == "changes_requested" and b.review_reason_codes == ["OTHER_DETAILS"]
    view = BusinessService(db_session).view(b, None)
    assert view["review_reasons"] == [
        {"code": "OTHER_DETAILS", "message": CHANGE_REASONS["OTHER_DETAILS"]}
    ]


async def test_pep_approval_needs_pep_permission(admin_ctx, login_admin, queued):
    client, db, _ = admin_ctx
    _on(db)
    b = _ready(db)
    o = db.query(BusinessOfficer).filter_by(business_id=b.id).first()
    o.screening, o.is_pep = "cleared_by_compliance", True
    db.commit()

    # Compliance cannot approve a PEP business alone: a request is filed.
    await login_admin(email="maker@x.com", role=C)
    r = await client.post(f"{API}/{b.id}/approve", json={"note": "pep reviewed"}, headers=CSRF)
    assert r.status_code == 202, r.text
    approval = r.json()["data"]["approval"]
    assert approval["action_type"] == "business.approve_pep" and approval["status"] == "pending"
    assert queued == []
    assert not db.query(BusinessVerificationEvent).filter_by(reason_code=APPROVED_REASON).all()
    maker = db.query(AdminUser).filter_by(email="maker@x.com").one()
    approval_id = uuid.UUID(approval["id"])
    with pytest.raises(Exception) as e:  # the maker cannot approve their own request
        AdminApprovalService.approve(db, approver=maker, approval_id=approval_id)
    assert getattr(e.value, "code", "") == "APPROVAL_SELF_APPROVE"

    # Support cannot even ask.
    client.cookies.clear()
    await login_admin(email="sup@x.com", role=U)
    r = await client.post(f"{API}/{b.id}/approve", json={"note": "abc"}, headers=CSRF)
    assert r.status_code == 403

    # A second compliance officer approves: decision recorded, send queued.
    checker = _admin(db, "checker@x.com", C)
    AdminApprovalService.approve(db, approver=checker, approval_id=approval_id)
    db.expire_all()
    assert db.get(AdminApproval, approval_id).status == "executed"
    ev = db.query(BusinessVerificationEvent).filter_by(reason_code=APPROVED_REASON).one()
    assert ev.actor_admin_id == checker.id
    assert queued == [(b.id, checker.id)]
    row = db.query(AdminAuditLog).filter_by(action="business.approve").one()
    assert row.approval_id == approval_id and row.after["pep_officer"] is True


async def test_superadmin_approves_pep_directly(admin_ctx, login_admin, queued):
    client, db, _ = admin_ctx
    _on(db)
    b = _ready(db)
    o = db.query(BusinessOfficer).filter_by(business_id=b.id).first()
    o.screening, o.is_pep = "cleared_by_compliance", True
    db.commit()
    await login_admin(role=S)
    r = await client.post(f"{API}/{b.id}/approve", json={"note": "pep accepted"}, headers=CSRF)
    assert r.status_code == 200, r.text
    assert len(queued) == 1


# ── screening decisions ──────────────────────────────────────────────────


async def test_screening_decisions(admin_ctx, login_admin, queued):
    client, db, _ = admin_ctx
    _on(db)
    b = _ready(db)
    o1, o2 = db.query(BusinessOfficer).filter_by(business_id=b.id).all()
    o1.screening = o2.screening = "possible_match"
    db.commit()
    await login_admin(role=C)
    url = f"{API}/{b.id}/officers"
    r = await client.post(
        f"{url}/{o1.id}/screening", json={"decision": "pep", "note": "minister"}, headers=CSRF
    )
    assert r.status_code == 200, r.text
    r = await client.post(
        f"{url}/{o2.id}/screening", json={"decision": "sanctions", "note": "match"}, headers=CSRF
    )
    db.expire_all()
    assert (db.get(BusinessOfficer, o1.id).screening, db.get(BusinessOfficer, o1.id).is_pep) == (
        "cleared_by_compliance",
        True,
    )
    assert db.get(BusinessOfficer, o2.id).screening == "confirmed_match"
    again = await client.post(
        f"{url}/{o1.id}/screening", json={"decision": "pep", "note": "again"}, headers=CSRF
    )
    assert again.json()["error"]["code"] == "SCREENING_NOT_OPEN"
    assert (
        await client.post(
            f"{url}/{uuid.uuid4()}/screening", json={"decision": "pep", "note": "x y"}, headers=CSRF
        )
    ).status_code == 404
    # A confirmed sanctions match rejects a business that is not yet verified.
    assert db.get(Business, b.id).status == "rejected"
    r = await client.post(f"{API}/{b.id}/approve", json={"note": "abc"}, headers=CSRF)
    assert r.json()["error"]["code"] == "BUSINESS_NOT_IN_REVIEW"
    rows = db.query(AdminAuditLog).filter_by(action="business.screening_decision").all()
    assert {r.target_id for r in rows} == {str(o1.id), str(o2.id)}


async def test_queue_shows_pep_flag_to_reviewers(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    b = _ready(db, status="submitted")
    o = db.query(BusinessOfficer).filter_by(business_id=b.id).first()
    o.is_pep = True
    db.commit()
    _event(db, b, "submitted", from_status="draft", at=datetime.now(UTC) - timedelta(hours=1))
    await login_admin(role=C)
    item = (await client.get(API)).json()["data"]["items"][0]
    assert item["has_pep_officer"] is True and item["overdue"] is False


def test_service_detail_counts_only_current_approval(db_session):
    """An approval from an earlier review round is not shown as current."""
    b = _ready(db_session)
    admin = _admin(db_session, "a@x.com", S)
    old = datetime.now(UTC) - timedelta(days=2)
    _event(
        db_session,
        b,
        "in_review",
        from_status="in_review",
        at=old,
        admin_id=admin.id,
        reason=APPROVED_REASON,
    )
    _event(db_session, b, "in_review", from_status="kyb_rejected", admin_id=None)
    detail = BusinessAdminService(db_session).detail(admin, b.id)
    assert detail["review"]["approved"] is None


# ── review fixes ─────────────────────────────────────────────────────────


async def test_send_refuses_without_an_approval_this_round(db_session, fake):
    """A queued or retried send never sends what nobody approved: an approval
    from an earlier round (before changes and a new claim) does not count."""
    _on(db_session)
    b = _ready(db_session)
    assert await run_kyb_send(db_session, b.id) == "not_ready:not_approved"
    old = datetime.now(UTC) - timedelta(hours=2)
    _claimed(db_session, b, approved=True, at=old)
    _event(
        db_session, b, "changes_requested", from_status="in_review", at=old + timedelta(minutes=5)
    )
    _event(
        db_session, b, "submitted", from_status="changes_requested", at=old + timedelta(minutes=9)
    )
    _claimed(db_session, b, at=old + timedelta(minutes=10))  # new round, no approval yet
    assert await run_kyb_send(db_session, b.id) == "not_ready:not_approved"
    db_session.expire_all()
    assert db_session.get(Business, b.id).anchor_customer_id is None


async def test_send_refuses_when_a_check_reopened_after_approval(db_session, fake):
    _on(db_session)
    b = _ready(db_session)
    _claimed(db_session, b, approved=True)
    o = db_session.query(BusinessOfficer).filter_by(business_id=b.id).first()
    o.screening = "possible_match"
    db_session.commit()
    assert await run_kyb_send(db_session, b.id) == "not_ready:checks_open"
    db_session.expire_all()
    assert db_session.get(Business, b.id).kyb_send_started_at is None


async def test_send_that_outlived_its_claim_frees_it(db_session, fake, monkeypatch):
    from sqlalchemy import update

    from app.services.business_kyb import BusinessKybService, KybNotReady

    b = _ready(db_session)

    async def _moved_meanwhile(self, business):
        self._db.execute(
            update(Business).where(Business.id == business.id).values(status="changes_requested")
        )
        self._db.commit()

    monkeypatch.setattr(BusinessKybService, "_send", _moved_meanwhile)
    with pytest.raises(KybNotReady) as e:
        await BusinessKybService(db_session, fake).send_to_anchor(b.id)
    assert e.value.reason == "moved"
    db_session.expire_all()
    b = db_session.get(Business, b.id)
    assert b.status == "changes_requested" and b.kyb_send_started_at is None


async def test_support_sees_reject_code_as_rejected(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    b = _ready(db)
    await login_admin(email="comp@x.com", role=C)
    await client.post(
        f"{API}/{b.id}/reject",
        json={"reason_code": "fraud_suspected", "note": "internal"},
        headers=CSRF,
    )
    client.cookies.clear()
    await login_admin(email="sup@x.com", role=U)
    text = (await client.get(f"{API}/{b.id}")).text
    assert "fraud_suspected" not in text
    codes = [e["reason_code"] for e in json.loads(text)["data"]["events"]]
    assert codes[0] == "rejected"


async def test_stale_pep_approval_refused(admin_ctx, login_admin, queued):
    """A PEP request from an earlier review round cannot be approved after
    the customer changed the business and it was claimed again."""
    client, db, _ = admin_ctx
    _on(db)
    b = _ready(db)
    _claimed(db, b, at=datetime.now(UTC) - timedelta(hours=1))
    o = db.query(BusinessOfficer).filter_by(business_id=b.id).first()
    o.screening, o.is_pep = "cleared_by_compliance", True
    db.commit()
    await login_admin(email="maker@x.com", role=C)
    r = await client.post(f"{API}/{b.id}/approve", json={"note": "pep reviewed"}, headers=CSRF)
    approval_id = uuid.UUID(r.json()["data"]["approval"]["id"])
    assert db.get(AdminApproval, approval_id).payload["review_round"]
    # changes, resubmit, a new claim: a new round
    await client.post(
        f"{API}/{b.id}/request-changes",
        json={"reasons": ["OFFICER_DETAILS"], "note": "new director"},
        headers=CSRF,
    )
    _event(db, b, "submitted", from_status="changes_requested")
    db.get(Business, b.id).status = "submitted"
    db.commit()
    await client.post(f"{API}/{b.id}/claim", headers=CSRF)
    checker = _admin(db, "checker@x.com", C)
    with pytest.raises(Exception) as e:
        AdminApprovalService.approve(db, approver=checker, approval_id=approval_id)
    assert getattr(e.value, "code", "") == "APPROVAL_STALE"
    assert queued == []
    db.expire_all()
    assert db.get(AdminApproval, approval_id).status == "pending"


def test_clock_restarts_when_the_partner_refuses(db_session):
    b = _ready(db_session)
    admin = _admin(db_session, "a@x.com", C)
    _event(
        db_session, b, "submitted", from_status="draft", at=datetime.now(UTC) - timedelta(days=20)
    )
    back = datetime.now(UTC) - timedelta(minutes=1)
    _event(db_session, b, "in_review", from_status="kyb_rejected", at=back)
    detail = BusinessAdminService(db_session).detail(admin, b.id)
    assert detail["review"]["overdue"] is False
    assert detail["review"]["review_started_at"] == back.isoformat()
    item = BusinessAdminService(db_session).list_queue(admin)["items"][0]
    assert item["overdue"] is False and item["review_started_at"] == back.isoformat()
