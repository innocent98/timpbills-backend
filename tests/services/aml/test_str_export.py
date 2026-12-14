"""STR package, CTR export and monthly summary (AML plan 4.5, Task 11)."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.pii_crypto import encrypt_pii
from app.core.security import hash_password
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.aml_alert import AmlAlert
from app.db.models.screening_result import ScreeningResult
from app.db.models.transaction import Transaction
from app.db.models.transaction_hold import TransactionHold
from app.db.models.user import KycLevel, User
from app.services import user_access_service as uas_mod
from app.services.aml import management_report, str_export
from app.services.aml.case_service import CaseService

BVN = "22212345678"  # placeholder, not a real BVN


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    import base64
    import os

    from app.core.config import settings

    # A throwaway key made at run time (no key-like literal in the repo).
    monkeypatch.setattr(
        settings, "PII_ENCRYPTION_KEYS", "k1:" + base64.b64encode(os.urandom(32)).decode()
    )
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k1")
    monkeypatch.setattr(uas_mod, "enqueue_anchor_freeze_sync", lambda uid: None)
    monkeypatch.setattr(uas_mod, "enqueue_card_freeze_sync", lambda uid: None)
    monkeypatch.setattr(uas_mod, "notify_access_change", lambda u, s: None)


def _admin(db, role, email):
    a = AdminUser(email=email, password_hash=hash_password("pw"), full_name=email, role=role)
    db.add(a)
    db.commit()
    return a


@pytest.fixture
def comp(db_session):
    return _admin(db_session, AdminRole.compliance, "comp@example.com")


@pytest.fixture
def user(db_session):
    u = User(
        email="subject@example.com",
        phone="+2348031234567",
        full_name="Str Subject",
        password_hash="x",
        kyc_level=KycLevel.tier_2,
        bvn_ciphertext=encrypt_pii(BVN),
        address="1 Placeholder Street",
    )
    db_session.add(u)
    db_session.commit()
    return u


def _tx(db, user, amount, *, when=None, status=TransactionStatus.success, ref=None):
    t = Transaction(
        user_id=user.id,
        reference=ref or f"TX{uuid4().hex[:10]}",
        type=TransactionType.p2p_sent,
        status=status,
        amount=Decimal(amount),
        meta={},
    )
    if when is not None:
        t.created_at = when
    db.add(t)
    db.commit()
    return t


def test_str_export_contains_subject_transactions_alerts_actions_and_masks_bvn(
    db_session, comp, user
):
    alert = AmlAlert(
        rule_code="R13",
        user_id=user.id,
        severity="high",
        dedupe_key=uuid4().hex,
        context={"why": "watch list"},
    )
    db_session.add(alert)
    db_session.commit()
    tx = _tx(db_session, user, "250000.00")
    hold = TransactionHold(
        reference="HLDTEST0001",
        user_id=user.id,
        rail="bank",
        amount=Decimal("90000"),
        fingerprint="fp",
        source="watchlist",
        rule_code="R13",
        status="pending",
    )
    db_session.add(hold)
    db_session.commit()
    case = CaseService.open(
        db_session,
        actor=comp,
        user_id=user.id,
        source="alert",
        alert_ids=[alert.id],
        note="Money passes straight through",
    )
    CaseService.link(
        db_session, actor=comp, case_id=case.id, link_type="transaction", target_id=tx.reference
    )
    db_session.commit()
    CaseService.decide(
        db_session,
        actor=comp,
        case_id=case.id,
        decision="restrict",
        reason="Mule pattern confirmed with the bank",
    )
    db_session.commit()

    pkg = str_export.str_package(db_session, actor=comp, case_id=case.id)
    db_session.commit()
    assert pkg["case"]["case_number"] == case.case_number
    assert pkg["subject"]["full_name"] == "Str Subject"
    assert pkg["subject"]["bvn"] == "*******5678"
    assert BVN not in str(pkg) and BVN not in str_export.render_html(pkg)
    # Compliance may see full customer details (users.view).
    assert pkg["subject"]["pii"] == "full" and pkg["subject"]["phone"] == "+2348031234567"
    assert [n["text"] for n in pkg["narrative"]] == ["Money passes straight through"]
    assert any(t["reference"] == tx.reference and t["linked_to_case"] for t in pkg["transactions"])
    assert [a["id"] for a in pkg["alerts"]] == [str(alert.id)]
    assert pkg["actions"]["holds"][0]["reference"] == "HLDTEST0001"
    assert pkg["actions"]["access_changes"][0]["to_state"] == "restricted"
    assert {e["kind"] for e in pkg["timeline"]} >= {"opened", "linked", "note", "decision"}
    html = str_export.render_html(pkg)
    assert case.case_number in html and "<script" not in html


def test_str_export_masks_contact_details_without_full_pii(db_session, user, monkeypatch):
    a = _admin(db_session, AdminRole.compliance, "c2@example.com")
    case = CaseService.open(db_session, actor=a, user_id=user.id, source="manual")
    db_session.commit()
    monkeypatch.setattr(str_export, "has_permission", lambda role, perm: False)
    s = str_export.str_package(db_session, actor=a, case_id=case.id)["subject"]
    assert s["pii"] == "masked"
    assert "1234567" not in (s["phone"] or "") and s["email"].startswith("s***@")
    assert s["address"] == "on file" and s["date_of_birth"] is None


def test_html_escapes_case_text(db_session, comp, user):
    case = CaseService.open(
        db_session, actor=comp, user_id=user.id, source="manual", note="<script>alert(1)</script>"
    )
    db_session.commit()
    html = str_export.render_html(str_export.str_package(db_session, actor=comp, case_id=case.id))
    assert "<script>alert(1)" not in html and "&lt;script&gt;" in html


def test_str_filed_once(db_session, comp, user):
    from app.services.aml.case_service import CaseError

    case = CaseService.open(db_session, actor=comp, user_id=user.id, source="manual")
    db_session.commit()
    with pytest.raises(CaseError) as exc:
        str_export.record_str_filed(
            db_session, actor=comp, case_id=case.id, str_reference="GOAML-0001"
        )
    assert exc.value.code == "SUSPICION_NOT_FORMED"
    db_session.rollback()
    CaseService.mark_suspicion_formed(
        db_session, actor=comp, case_id=case.id, reason="Funds pass straight through"
    )
    db_session.commit()
    for bad in ("<script>", "ab", "GOAML\n1"):
        with pytest.raises(CaseError) as exc:
            str_export.record_str_filed(db_session, actor=comp, case_id=case.id, str_reference=bad)
        assert exc.value.code == "STR_REFERENCE_INVALID"
    str_export.record_str_filed(db_session, actor=comp, case_id=case.id, str_reference="GOAML-0001")
    db_session.commit()

    with pytest.raises(CaseError) as exc:
        str_export.record_str_filed(
            db_session, actor=comp, case_id=case.id, str_reference="GOAML-0002"
        )
    assert exc.value.code == "STR_ALREADY_FILED"


def test_ctr_export_boundary_at_5_000_000(db_session, comp, user):
    day = datetime(2026, 12, 1, 10, tzinfo=UTC)
    below = _tx(db_session, user, "4999999.99", when=day)
    at = _tx(db_session, user, "5000000.00", when=day)
    above = _tx(db_session, user, "7500000.00", when=day + timedelta(days=1))
    _tx(db_session, user, "9000000.00", when=day, status=TransactionStatus.failed)
    _tx(db_session, user, "9000000.00", when=day - timedelta(days=1))  # before the range

    out = str_export.ctr_rows(
        db_session, actor=comp, date_from=date(2026, 12, 1), date_to=date(2026, 12, 2)
    )
    db_session.commit()
    refs = [r["reference"] for r in out["items"]]
    assert refs == [at.reference, above.reference]
    assert below.reference not in refs and out["threshold"] == "5000000.00"
    assert db_session.query(AdminAuditLog).filter_by(action="aml.ctr_export").count() == 1
    with pytest.raises(str_export.ReportError):
        str_export.ctr_rows(
            db_session, actor=comp, date_from=date(2026, 12, 2), date_to=date(2026, 12, 1)
        )


def test_summary_counts_by_rule_and_outcome(db_session, comp, user):
    now = datetime.now(UTC)
    month = now.strftime("%Y-%m")
    for rule, status in (
        ("R13", "new"),
        ("R13", "escalated"),
        ("R13", "escalated"),
        ("R02", "closed_false_positive"),
    ):
        db_session.add(
            AmlAlert(
                rule_code=rule,
                user_id=user.id,
                severity="high",
                dedupe_key=uuid4().hex,
                context={},
                status=status,
                created_at=now,
            )
        )
    db_session.add(
        ScreeningResult(
            subject_type="user",
            subject_id=str(user.id),
            user_id=user.id,
            context="manual",
            provider="noop",
            outcome="clear",
            matches=[],
            checked_at=now,
        )
    )
    db_session.commit()
    case = CaseService.open(db_session, actor=comp, user_id=user.id, source="manual")
    db_session.commit()
    CaseService.decide(
        db_session,
        actor=comp,
        case_id=case.id,
        decision="clear",
        reason="Salary payments, employer letter on file",
    )
    db_session.commit()

    r = management_report.summary(db_session, actor=comp, month=month)
    assert r["alerts"]["total"] == 4
    assert r["alerts"]["by_rule_and_status"] == {
        "R02": {"closed_false_positive": 1},
        "R13": {"escalated": 2, "new": 1},
    }
    assert r["screening"]["by_outcome"] == {"clear": 1}
    assert r["cases"]["opened"] == 1 and r["cases"]["closed_by_decision"] == {"clear": 1}
    assert any(a["email"] == "comp@example.com" for a in r["admin_access_review"])
    with pytest.raises(str_export.ReportError) as exc:
        management_report.summary(db_session, actor=comp, month="2026-13")
    assert exc.value.code == "INVALID_MONTH"


def test_summary_lists_break_glass_uses(db_session, comp, user):
    boss = _admin(db_session, AdminRole.superadmin, "boss@example.com")
    now = datetime.now(UTC)
    common = {
        "payload": {},
        "payload_hash": uuid4().hex,
        "requested_by": boss.id,
        "requested_at": now,
        "expires_at": now + timedelta(days=1),
        "decided_by": boss.id,
        "decided_at": now,
        "status": "approved",
    }
    db_session.add(
        AdminApproval(
            action_type="setting.change",
            reason="night incident",
            decision_reason="alone on call",
            self_approved=True,
            **common,
        )
    )
    db_session.add(
        AdminApproval(
            action_type="setting.change",
            reason="normal change",
            self_approved=False,
            **{**common, "payload_hash": uuid4().hex},
        )
    )
    db_session.commit()
    r = management_report.summary(db_session, actor=comp, month=now.strftime("%Y-%m"))
    uses = r["approvals"]["break_glass_uses"]
    assert len(uses) == 1
    assert uses[0]["requested_by"] == "boss@example.com" and uses[0]["reason"] == "night incident"
    assert r["approvals"]["by_action_and_status"] == {"setting.change": {"approved": 2}}
