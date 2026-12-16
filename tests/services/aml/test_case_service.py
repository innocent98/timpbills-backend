"""AML cases, notes, attachments and customer risk rating (plan 4.4, Task 8)."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.core.security import hash_password
from app.core.sealed_bytes import open_bytes
from app.db.models._enums import UserAccessState
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_note import AdminNote
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.aml_alert import AmlAlert
from app.db.models.aml_case import (
    AmlCase,
    AmlCaseAttachment,
    AmlCaseEvent,
    AmlCaseLink,
    UserRiskRatingEvent,
    attachment_seal_owner,
)
from app.db.models.screening_result import ScreeningResult
from app.db.models.user import KycLevel, User
from app.db.models.user_access_event import UserAccessEvent
from app.services import user_access_service as uas_mod
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.aml import case_service as case_mod
from app.services.aml import risk_rating
from app.services.aml.case_service import CaseError, CaseService
from app.services.aml.watchlist_service import resolve_screening

PDF = b"%PDF-1.4\n" + b"0" * 200
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 200


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    sent: list = []
    monkeypatch.setattr(uas_mod, "enqueue_anchor_freeze_sync", lambda uid: None)
    monkeypatch.setattr(uas_mod, "enqueue_card_freeze_sync", lambda uid: None)
    monkeypatch.setattr(uas_mod, "notify_access_change", lambda u, s: sent.append(s))
    return sent


def _admin(db, role, email):
    a = AdminUser(email=email, password_hash=hash_password("pw"), full_name=email, role=role)
    db.add(a)
    db.commit()
    return a


@pytest.fixture
def comp(db_session):
    return _admin(db_session, AdminRole.compliance, "comp@example.com")


@pytest.fixture
def boss(db_session):
    return _admin(db_session, AdminRole.superadmin, "boss@example.com")


@pytest.fixture
def user(db_session):
    u = User(
        email=f"{uuid4().hex[:6]}@example.com",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Case Subject",
        password_hash="x",
        kyc_level=KycLevel.tier_2,
    )
    db_session.add(u)
    db_session.commit()
    return u


def _alert(db, user, severity="high", key=None):
    a = AmlAlert(
        rule_code="R13",
        user_id=user.id,
        severity=severity,
        dedupe_key=key or uuid4().hex,
        context={},
    )
    db.add(a)
    db.commit()
    return a


def _case(db, comp, user, **kw):
    case = CaseService.open(
        db, actor=comp, user_id=user.id, source=kw.pop("source", "manual"), **kw
    )
    db.commit()
    return case


# ── open, number, links ──────────────────────────────────────────────────


def test_open_numbers_cases_and_escalates_alerts(db_session, comp, user):
    alert = _alert(db_session, user)
    first = _case(db_session, comp, user, source="alert", alert_ids=[alert.id], note="start")
    second = _case(db_session, comp, user)
    year = datetime.now(UTC).year
    assert first.case_number == f"AML-{year}-0001"
    assert second.case_number == f"AML-{year}-0002"
    assert first.priority == "high" and first.sla_due_at is not None
    assert db_session.get(AmlAlert, alert.id).status == "escalated"
    assert db_session.query(AdminNote).filter_by(target_type="case").count() == 1
    assert {e.kind for e in db_session.query(AmlCaseEvent)} >= {"opened", "linked", "note"}
    assert db_session.query(AdminAuditLog).filter_by(action="case.open").count() == 2

    # An alert belongs to one case only.
    with pytest.raises(CaseError) as exc:
        CaseService.open(
            db_session, actor=comp, user_id=user.id, source="alert", alert_ids=[alert.id]
        )
    assert exc.value.code == "ALERT_IN_OTHER_CASE"


def test_link_checks_the_target_belongs_to_the_customer(db_session, comp, user):
    case = _case(db_session, comp, user)
    other = User(email="o@example.com", phone="+2348000000001", full_name="O", password_hash="x")
    db_session.add(other)
    db_session.commit()
    with pytest.raises(CaseError) as exc:
        CaseService.link(
            db_session,
            actor=comp,
            case_id=case.id,
            link_type="alert",
            target_id=str(_alert(db_session, other).id),
        )
    assert exc.value.code == "TARGET_OTHER_USER"
    link = CaseService.link(
        db_session,
        actor=comp,
        case_id=case.id,
        link_type="alert",
        target_id=str(_alert(db_session, user).id),
    )
    assert link.link_type == "alert"


# ── notes ────────────────────────────────────────────────────────────────


def test_notes_cannot_be_edited_or_deleted(db_session, comp, user):
    case = _case(db_session, comp, user)
    note = CaseService.add_note(db_session, actor=comp, case_id=case.id, body="first finding")
    db_session.commit()
    # No service path edits or deletes a note, and the generic notes route
    # only appends. Postgres refuses UPDATE and DELETE on admin_notes and on
    # the case timeline (trigger; tests/pg covers the trigger itself).
    assert not any(n for n in dir(CaseService) if "edit" in n or "delete" in n)
    from app.db.models._append_only import APPEND_ONLY_TABLES

    assert {"aml_case_events", "aml_case_attachments", "user_risk_rating_events"} <= set(
        APPEND_ONLY_TABLES
    )
    # A closed case still takes notes: the record grows, it never changes.
    CaseService.decide(
        db_session,
        actor=comp,
        case_id=case.id,
        decision="clear",
        reason="No suspicion after review of all activity",
    )
    db_session.commit()
    CaseService.add_note(db_session, actor=comp, case_id=case.id, body="later note")
    db_session.commit()
    bodies = [n.body for n in db_session.query(AdminNote).order_by(AdminNote.created_at)]
    assert bodies[0] == "first finding" and note.body == "first finding" and len(bodies) == 2


# ── attachments ──────────────────────────────────────────────────────────


def test_attachment_wrong_type_or_over_5mb_rejected(db_session, comp, user):
    case = _case(db_session, comp, user)
    big = PDF + b"0" * (5 * 1024 * 1024)
    with pytest.raises(CaseError) as exc:
        CaseService.attach(
            db_session,
            actor=comp,
            case_id=case.id,
            filename="a.pdf",
            mime="application/pdf",
            data=big,
        )
    assert (exc.value.code, exc.value.status) == ("ATTACHMENT_TOO_LARGE", 413)
    for name, mime, data in (
        ("a.exe", "application/octet-stream", b"MZ\x90\x00" + b"0" * 100),
        ("a.pdf", "application/pdf", b"<html>not a pdf</html>"),
        ("a.png", "image/png", PDF),  # declared type disagrees with the bytes
    ):
        with pytest.raises(CaseError) as exc:
            CaseService.attach(
                db_session, actor=comp, case_id=case.id, filename=name, mime=mime, data=data
            )
        assert (exc.value.code, exc.value.status) == ("ATTACHMENT_TYPE_NOT_ALLOWED", 415), name
    assert db_session.query(AmlCaseAttachment).count() == 0


@pytest.fixture
def item_keys(monkeypatch):
    import base64
    import os

    from app.core.config import settings

    ring = ",".join(f"{k}:{base64.b64encode(os.urandom(32)).decode()}" for k in ("k1", "k2"))
    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", ring)
    monkeypatch.setattr(settings, "ITEM_ACTIVE_KEY_ID", "k1")


def test_attachment_encrypted_at_rest(db_session, comp, user, item_keys):
    case = _case(db_session, comp, user)
    att = CaseService.attach(
        db_session,
        actor=comp,
        case_id=case.id,
        filename='../../etc/"pass".png',
        mime="image/png",
        data=PNG,
    )
    db_session.commit()
    row = db_session.get(AmlCaseAttachment, att.id)
    assert PNG not in bytes(row.file_ciphertext)
    assert bytes(row.file_ciphertext).startswith(b"v1|")
    assert open_bytes(row.file_ciphertext, owner=attachment_seal_owner(row.id)) == PNG
    # Bound to its own row: the same blob under another id does not open.
    with pytest.raises(ValueError):
        open_bytes(row.file_ciphertext, owner=attachment_seal_owner(uuid4()))
    assert row.mime == "image/png" and row.filename == "pass_.png"
    assert len(row.sha256) == 64


def test_download_is_audited(db_session, comp, user, item_keys):
    case = _case(db_session, comp, user)
    att = CaseService.attach(
        db_session,
        actor=comp,
        case_id=case.id,
        filename="letter.pdf",
        mime="application/pdf",
        data=PDF,
    )
    db_session.commit()
    got, data = CaseService.download(db_session, actor=comp, case_id=case.id, attachment_id=att.id)
    db_session.commit()
    assert data == PDF and got.id == att.id
    row = db_session.query(AdminAuditLog).filter_by(action="case.attachment_download").one()
    assert row.target_id == str(case.id)
    assert db_session.query(AmlCaseEvent).filter_by(kind="attachment_download").count() == 1


# ── decisions ────────────────────────────────────────────────────────────


def test_clear_decision_requires_reason(db_session, comp, user):
    case = _case(db_session, comp, user)
    for reason in ("", "   ", "too short"):
        with pytest.raises(CaseError) as exc:
            CaseService.decide(
                db_session, actor=comp, case_id=case.id, decision="clear", reason=reason
            )
        assert exc.value.code == "DECISION_REASON_REQUIRED"
    out = CaseService.decide(
        db_session,
        actor=comp,
        case_id=case.id,
        decision="clear",
        reason="Salary payments, employer letter on file",
    )
    db_session.commit()
    assert out["access"] == "none"
    case = db_session.get(AmlCase, case.id)
    assert (case.status, case.decision) == ("closed", "clear")
    assert case.retain_until.year == case.closed_at.year + 7
    assert db_session.get(User, user.id).aml_risk_rating == "low"
    with pytest.raises(CaseError) as exc:
        CaseService.decide(
            db_session, actor=comp, case_id=case.id, decision="clear", reason="once more please"
        )
    assert exc.value.code == "CASE_CLOSED"


def test_decision_suspend_runs_user_access_service(db_session, comp, user, _quiet):
    case = _case(db_session, comp, user)
    out = CaseService.decide(
        db_session,
        actor=comp,
        case_id=case.id,
        decision="suspend",
        reason="Mule pattern confirmed with the bank",
        notify=True,
    )
    db_session.commit()
    assert out["access"] == "suspended" and out["revoke_sessions"] is True
    u = db_session.get(User, user.id)
    assert u.access_state == UserAccessState.suspended
    assert u.access_reason_code == "aml_alert"
    assert u.tokens_revoked_at is not None
    ev = db_session.query(UserAccessEvent).one()
    assert ev.case_id == case.id and ev.reason_code == "aml_alert"
    assert db_session.query(AdminAuditLog).filter_by(action="user.suspend").count() == 1
    assert db_session.query(AdminAuditLog).filter_by(action="case.decide").count() == 1
    assert _quiet == [UserAccessState.suspended]  # the neutral 4.1 notice only
    # Acting on the customer raises their risk rating.
    assert u.aml_risk_rating == "high"
    assert db_session.query(UserRiskRatingEvent).one().source == "case"


def test_refused_access_change_rolls_the_decision_back(db_session, comp, user, monkeypatch):
    case = _case(db_session, comp, user)

    def _boom(*a, **k):
        raise uas_mod.UserAccessError("ACCESS_STATE_CONFLICT", 409, "nope")

    monkeypatch.setattr(
        uas_mod.UserAccessService, "restrict", classmethod(lambda cls, *a, **k: _boom())
    )
    with pytest.raises(uas_mod.UserAccessError):
        CaseService.decide(
            db_session,
            actor=comp,
            case_id=case.id,
            decision="restrict",
            reason="Funds through many new accounts",
        )
    db_session.rollback()
    assert db_session.get(AmlCase, case.id).status == "open"


def test_close_decision_opens_the_close_approval(db_session, comp, user):
    case = _case(db_session, comp, user)
    out = CaseService.decide(
        db_session,
        actor=comp,
        case_id=case.id,
        decision="close_account",
        reason="Account used to move fraud proceeds",
    )
    db_session.commit()
    assert out["access"] == "close_requested"
    approval = db_session.query(AdminApproval).one()
    assert approval.action_type == "user.close"
    case = db_session.get(AmlCase, case.id)
    assert case.decision_approval_id == approval.id and case.status == "closed"
    assert db_session.get(User, user.id).access_state == UserAccessState.active


def test_suspicion_starts_the_str_clock_once(db_session, comp, user):
    case = _case(db_session, comp, user)
    CaseService.mark_suspicion_formed(
        db_session, actor=comp, case_id=case.id, reason="Structuring below the threshold"
    )
    db_session.commit()
    summary = case_mod.case_summary(db_session.get(AmlCase, case.id))
    formed = datetime.fromisoformat(summary["suspicion_formed_at"])
    due = datetime.fromisoformat(summary["str_due_at"])
    assert (due - formed).total_seconds() == 24 * 3600
    with pytest.raises(CaseError) as exc:
        CaseService.mark_suspicion_formed(
            db_session, actor=comp, case_id=case.id, reason="Structuring below the threshold"
        )
    assert exc.value.code == "SUSPICION_ALREADY_FORMED"


# ── customer risk rating ─────────────────────────────────────────────────


def test_lowering_high_rating_needs_approval(db_session, comp, boss, user):
    boss2 = _admin(db_session, AdminRole.superadmin, "boss2@example.com")
    # Raising applies at once.
    risk_rating.change_rating(
        db_session, actor=comp, user_id=user.id, rating="high", reason="PEP family member"
    )
    db_session.commit()
    assert db_session.get(User, user.id).aml_risk_rating == "high"

    # Lowering from high is an approval, not a change.
    approval = risk_rating.change_rating(
        db_session, actor=boss, user_id=user.id, rating="low", reason="Relationship ended"
    )
    assert isinstance(approval, AdminApproval) and approval.action_type == "user.risk_lower"
    assert db_session.get(User, user.id).aml_risk_rating == "high"

    # Compliance cannot approve; the requester cannot approve alone, not
    # even with break-glass.
    with pytest.raises(AdminApprovalError):
        AdminApprovalService.approve(db_session, approver=comp, approval_id=approval.id)
    with pytest.raises(AdminApprovalError) as exc:
        AdminApprovalService.approve(
            db_session,
            approver=boss,
            approval_id=approval.id,
            break_glass=True,
            reason="urgent and alone",
        )
    assert exc.value.code == "BREAK_GLASS_NOT_ALLOWED"

    AdminApprovalService.approve(db_session, approver=boss2, approval_id=approval.id)
    db_session.commit()
    assert db_session.get(User, user.id).aml_risk_rating == "low"
    events = db_session.query(UserRiskRatingEvent).order_by(UserRiskRatingEvent.created_at).all()
    assert [(e.from_rating, e.to_rating, e.source) for e in events] == [
        ("low", "high", "manual"),
        ("high", "low", "approval"),
    ]
    assert events[1].approval_id == approval.id


def test_confirmed_sanctions_match_raises_rating(db_session, comp, user):
    row = ScreeningResult(
        subject_type="user",
        subject_id=str(user.id),
        user_id=user.id,
        context="onboarding",
        provider="noop",
        outcome="match",
        matches=[
            {"source": "watchlist", "list_type": "sanctions", "kind": "name", "display": "C S"}
        ],
        checked_at=datetime.now(UTC),
        resolution="open",
    )
    db_session.add(row)
    db_session.commit()
    resolve_screening(
        db_session, actor=comp, result_id=row.id, resolution="confirmed", note="same person"
    )
    db_session.commit()
    assert db_session.get(User, user.id).aml_risk_rating == "high"
    assert db_session.query(UserRiskRatingEvent).one().screening_result_id == row.id


def test_links_table_holds_an_alert_once(db_session, comp, user):
    alert = _alert(db_session, user)
    case = _case(db_session, comp, user, alert_ids=[alert.id])
    assert db_session.query(AmlCaseLink).filter_by(case_id=case.id).count() == 1


# ── review fixes ─────────────────────────────────────────────────────────


def test_decision_on_an_already_limited_account_records_the_aml_reason(db_session, comp, user):
    from app.services.user_access_service import UserAccessService

    # Restricted first for a reason one admin may lift.
    UserAccessService.restrict(
        db_session, actor=comp, user_id=user.id, reason_code="customer_request",
        note="asked by the customer", notify=False, notify_off_reason="customer asked for it",
    )
    u = db_session.get(User, user.id)
    assert UserAccessService.needs_approval_to_lift(db_session, u) is False

    case = _case(db_session, comp, user)
    out = CaseService.decide(
        db_session, actor=comp, case_id=case.id, decision="restrict",
        reason="Mule pattern confirmed with the bank",
    )
    db_session.commit()
    assert out["access"] == "already_limited"
    u = db_session.get(User, user.id)
    assert u.access_state == UserAccessState.restricted and u.access_reason_code == "aml_alert"
    last = db_session.query(UserAccessEvent).order_by(UserAccessEvent.created_at.desc()).first()
    assert (last.reason_code, last.case_id) == ("aml_alert", case.id)
    # Lifting now needs a second admin.
    assert UserAccessService.needs_approval_to_lift(db_session, u) is True


def test_new_evidence_blocks_a_pending_lowering(db_session, comp, boss, user):
    risk_rating.change_rating(
        db_session, actor=comp, user_id=user.id, rating="high", reason="PEP family member"
    )
    db_session.commit()
    approval = risk_rating.change_rating(
        db_session, actor=comp, user_id=user.id, rating="low", reason="Relationship ended"
    )
    db_session.commit()
    # A case decision lands while the lowering waits: recorded even though
    # the rating is already high.
    case = _case(db_session, comp, user)
    CaseService.decide(
        db_session, actor=comp, case_id=case.id, decision="refer_to_authorities",
        reason="Police asked for the file on this account",
    )
    db_session.commit()
    assert db_session.query(UserRiskRatingEvent).filter_by(source="case").count() == 1
    with pytest.raises(AdminApprovalError) as exc:
        AdminApprovalService.approve(db_session, approver=boss, approval_id=approval.id)
    assert exc.value.code == "RISK_RATING_NEW_EVIDENCE"
    db_session.rollback()
    assert db_session.get(User, user.id).aml_risk_rating == "high"


def test_case_numbers_pass_9999(db_session, comp, user):
    year = datetime.now(UTC).year
    db_session.add(
        AmlCase(case_number=f"AML-{year}-9999", user_id=user.id, source="manual",
                created_at=datetime.now(UTC), updated_at=datetime.now(UTC))
    )
    db_session.commit()
    assert _case(db_session, comp, user).case_number == f"AML-{year}-10000"
    assert _case(db_session, comp, user).case_number == f"AML-{year}-10001"


def test_attachment_storage_unavailable_is_503(db_session, comp, user, monkeypatch):
    from app.core.item_keyring import ItemCryptoNotConfigured

    def _no_keys(*a, **k):
        raise ItemCryptoNotConfigured("no keys")

    monkeypatch.setattr(case_mod, "seal_bytes", _no_keys)
    case = _case(db_session, comp, user)
    with pytest.raises(CaseError) as exc:
        CaseService.attach(
            db_session, actor=comp, case_id=case.id, filename="a.pdf",
            mime="application/pdf", data=PDF,
        )
    assert (exc.value.code, exc.value.status) == ("ATTACHMENT_STORAGE_UNAVAILABLE", 503)
