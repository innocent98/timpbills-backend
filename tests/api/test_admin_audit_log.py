"""Admin audit log wiring (AML plan Task 1, Review Focus 4).

Every admin write route, login, logout and failed login writes a chained audit
row in the same transaction as the action; if the audit insert fails the action
must not have happened; user-detail views are recorded; the log is readable and
verifiable through GET /admin/audit-log and /verify.
"""
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest

from app.api.deps import get_email_provider
from app.core.security import hash_password
from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    TransactionStatus,
    TransactionType,
    TransferReportReason,
)
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.integrations.email.fake import FakeEmailClient
from app.main import app
from app.services.admin_audit_service import AdminAuditService
from app.utils.references import new_transaction_reference
from tests.api.test_admin_anchor_book_transfers import _row as _book_row
from tests.api.test_admin_anchor_book_transfers import _user as _book_user
from tests.api.test_admin_anchor_drifts import _drift
from tests.api.test_admin_anchor_drifts import _user as _drift_user
from tests.api.test_admin_cards import seed_card, seed_report
from tests.api.test_admin_refunds import _seed_failed_bill_tx, _seed_target_user
from tests.services.test_earn_program import _seed_rules
from tests.api.test_admin_transfer_reports import _seed as _seed_reports

API = "/api/v1/admin"


def _rows(db):
    db.expire_all()
    return db.query(AdminAuditLog).order_by(AdminAuditLog.id).all()


def _plain_user(db, *, verified=False):
    u = User(
        email=f"t{uuid.uuid4().hex[:6]}@x.com",
        phone=f"+23480{uuid.uuid4().int % 10**8:08d}",
        full_name="Target Person",
        password_hash=hash_password("x" * 16),
        email_verified=verified,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


# --- fixture table: one valid call per write route -------------------------
# (method, route template as registered, action, builder(db) -> (url, json))


def _case_refund(db):
    u = _seed_target_user(db)
    tx = _seed_failed_bill_tx(db, u.id)
    return f"{API}/refunds/{tx.reference}/trigger", {"reason": "stuck on provider"}


def _case_resend(db):
    u = _plain_user(db, verified=False)
    return f"{API}/users/{u.id}/resend-verification-email", None


def _case_requery(db):
    u = _plain_user(db)
    tx = Transaction(
        user_id=u.id, reference=new_transaction_reference(user_id=str(u.id)),
        type=TransactionType.airtime, status=TransactionStatus.success,
        amount=Decimal("100.00"), fee=Decimal("0.00"), meta={},
    )
    db.add(tx)
    db.commit()
    return f"{API}/transactions/{tx.reference}/requery", None


def _case_retry(db):
    row = _book_row(db, _book_user(db))
    return f"{API}/anchor/book-transfers/{row.id}/retry", None


def _case_drift(db):
    d = _drift(db, _drift_user(db))
    return f"{API}/anchor/drifts/{d.id}/acknowledge", {"note": "checked with anchor"}


def _case_report(db):
    _a, _b, r1, _r2 = _seed_reports(db)
    return f"{API}/transfer-reports/{r1.id}/resolve", {"resolution_note": "sorted out"}


def _recall_report(db):
    """A report on a completed user to user transfer (AML Task 9)."""
    from app.services.transfer_report_service import TransferReportService

    sender, recipient = _funded_user(db), _funded_user(db)
    tx = Transaction(
        user_id=sender.id,
        reference=f"AUD-{sender.id.hex[:20]}",
        type=TransactionType.p2p_sent,
        status=TransactionStatus.success,
        amount=Decimal("100.00"),
        meta={},
    )
    db.add(tx)
    db.commit()
    got = Transaction(
        user_id=recipient.id,
        reference=f"AUD-{recipient.id.hex[:20]}",
        type=TransactionType.p2p_received,
        status=TransactionStatus.success,
        amount=Decimal("100.00"),
        meta={"counterparty_reference": tx.reference},
    )
    db.add(got)
    db.commit()
    db.add(
        AnchorBookTransfer(
            user_id=sender.id,
            counterparty_user_id=recipient.id,
            transaction_id=tx.id,
            direction=BookDirection.transfer,
            purpose=BookPurpose.p2p,
            status=BookStatus.completed,
            amount_kobo=10_000,
            base_reference=f"{tx.reference.lower()}-t",
            recipient_transaction_id=got.id,
        )
    )
    db.commit()
    return TransferReportService(db).report_transaction(
        sender, tx.reference, TransferReportReason.wrong_person, None
    )


def _case_report_status(db):
    report = _recall_report(db)
    return f"{API}/transfer-reports/{report.id}/status", {"status": "investigating"}


def _case_report_contact(db):
    report = _recall_report(db)
    return f"{API}/transfer-reports/{report.id}/contact-recipient", None


def _case_report_hold(db):
    report = _recall_report(db)
    return f"{API}/transfer-reports/{report.id}/hold", {
        "note": "disputed",
        "confirmed_unintended_recipient": True,
    }


def _case_report_decision(db):
    report = _recall_report(db)
    return f"{API}/transfer-reports/{report.id}/decision", {
        "resolution_code": "no_action",
        "note": "intended payment",
    }


def _case_update_user(db):
    u = _plain_user(db)
    return f"{API}/users/{u.id}", {"full_name": "Renamed Person"}


def _case_admin_create(db):
    return f"{API}/admins", {"email": "fresh.admin@example.com", "full_name": "Fresh Admin",
                             "role": "support", "password": ("x" * 16)}


def _case_admin_update(db):
    t = AdminUser(email="tgt@x.com", password_hash="h", full_name="Tgt")
    db.add(t)
    db.commit()
    return f"{API}/admins/{t.id}", {"role": "finance", "reason": "moved teams"}


def _pending_setting_request(db):
    from app.db.models.admin_user import AdminRole
    from app.services.admin_approval_service import AdminApprovalService

    maker = AdminUser(email="maker@x.com", password_hash="h", full_name="Maker",
                      role=AdminRole.finance)
    db.add(maker)
    db.commit()
    return AdminApprovalService.request(
        db, actor=maker, action_type="setting.change",
        payload={"key": "refund_approval_threshold", "value": "60000.00"}, reason="finance asked",
    )


def _case_approval_create(db):
    return f"{API}/approvals", {
        "action_type": "setting.change",
        "payload": {"key": "refund_approval_threshold", "value": "60000"}, "reason": "raise it",
    }


def _case_approval_approve(db):
    a = _pending_setting_request(db)
    return f"{API}/approvals/{a.id}/approve", {"reason": "checked with finance"}


def _case_approval_reject(db):
    a = _pending_setting_request(db)
    return f"{API}/approvals/{a.id}/reject", {"reason": "not now"}


def _case_cashback_change(db):
    _seed_rules(db)
    db.commit()
    return f"{API}/rewards/cashback/airtime", {"rate": "1.5", "reason": "lower it"}


def _case_setting_put(db):
    return f"{API}/settings/refund_approval_threshold", {"value": "70000", "reason": "raise it"}


def _case_restrict(db):
    u = _plain_user(db)
    return f"{API}/users/{u.id}/restrict", {"reason_code": "aml_alert", "note": "pattern"}


def _case_suspend(db):
    u = _plain_user(db)
    return f"{API}/users/{u.id}/suspend", {"reason_code": "fraud_suspected"}


def _case_reactivate(db):
    from app.db.models._enums import UserAccessState

    u = _plain_user(db)
    u.access_state, u.access_reason_code = UserAccessState.restricted, "customer_request"
    db.commit()
    return f"{API}/users/{u.id}/reactivate", {"note": "customer called back"}


def _case_close(db):
    u = _plain_user(db)
    return f"{API}/users/{u.id}/close", {"note": "customer asked to close",
                                         "reason_code": "customer_request"}


def _case_revoke(db):
    u = _plain_user(db)
    return f"{API}/users/{u.id}/revoke-sessions", {"reason": "lost phone"}


def _business(db, status, *, enabled=False, screening=None):
    from app.db.models.app_setting import AppSetting
    from app.db.models.business_officer import BusinessOfficer
    from tests.business._factories import make_business, make_user

    b = make_business(db, make_user(db), status=status)
    if enabled:
        db.merge(AppSetting(key="business_enabled", value="true"))
    officer = None
    if screening:
        # Placeholder ciphertext: nothing here decrypts it.
        officer = BusinessOfficer(
            business_id=b.id, is_director=True, first_name="Ada", last_name="Placeholder",
            date_of_birth=b.date_of_registration, nationality="NG", bvn_ciphertext="x",
            bvn_bidx="0" * 64, bvn_last4="0001", id_type="PASSPORT",
            id_number_ciphertext="x", id_number_last4="0001", screening=screening,
        )
        db.add(officer)
    db.commit()
    return b, officer


def _case_business_claim(db):
    b, _ = _business(db, "submitted")
    return f"{API}/businesses/{b.id}/claim", {"note": "mine"}


def _case_business_changes(db):
    b, _ = _business(db, "in_review")
    return f"{API}/businesses/{b.id}/request-changes", {
        "reasons": ["DOCUMENT_NOT_ACCEPTED"], "note": "blurry certificate"}


def _case_business_reject(db):
    b, _ = _business(db, "in_review")
    return f"{API}/businesses/{b.id}/reject", {"reason_code": "not_eligible", "note": "trust"}


def _case_business_approve(db):
    b, _ = _business(db, "in_review", enabled=True)
    return f"{API}/businesses/{b.id}/approve", {"note": "all checks done"}


def _case_business_name_screening(db):
    from app.db.models.screening_result import ScreeningResult

    b, _ = _business(db, "in_review")
    db.add(
        ScreeningResult(
            subject_type="business",
            subject_id=str(b.id),
            context="business",
            provider="noop",
            outcome="match",
            matches=[],
            resolution="open",
            user_id=b.owner_user_id,
        )
    )
    db.commit()
    return f"{API}/businesses/{b.id}/screening", {
        "decision": "false_positive",
        "note": "a different company",
    }


def _case_business_rescreen(db):
    b, _ = _business(db, "in_review")
    return f"{API}/businesses/{b.id}/rescreen", None


def _case_business_risk(db):
    b, _ = _business(db, "active")
    return f"{API}/businesses/{b.id}/risk-rating", {
        "rating": "high",
        "reason": "cash heavy trade seen",
    }


def _case_business_suspend(db):
    b, _ = _business(db, "active")
    return f"{API}/businesses/{b.id}/suspend", {
        "reason_code": "customer_request",
        "note": "owner asked",
    }


def _case_business_reactivate(db):
    b, _ = _business(db, "suspended")
    b.suspended_from = "active"
    b.compliance_suspended_at = datetime.now(UTC)
    b.compliance_suspend_reason = "customer_request"
    db.commit()
    return f"{API}/businesses/{b.id}/reactivate", {"note": "owner asked again"}


def _case_business_complete_review(db):
    b, _ = _business(db, "under_review")
    return f"{API}/businesses/{b.id}/complete-review", {"note": "change looks right"}


def _case_business_screening(db):
    b, o = _business(db, "in_review", screening="possible_match")
    return f"{API}/businesses/{b.id}/officers/{o.id}/screening", {
        "decision": "false_positive", "note": "different date of birth"}


# --- AML Task 6b: holds, flags, notes ---------------------------------------


def _ops(db):
    return db.query(AdminUser).filter_by(email="ops@x.com").one()


def _funded_user(db, balance="5000.00"):
    from app.db.models.wallet import Wallet

    u = _plain_user(db)
    db.add(Wallet(user_id=u.id, balance=Decimal(balance), balance_cap=Decimal("500000.00")))
    db.commit()
    return u


def _review_row(db, u):
    from app.db.models.transaction_hold import PaymentReview

    r = PaymentReview(user_id=u.id, min_amount=Decimal("0"), reason_code="fraud_suspected",
                      placed_by=_ops(db).id)
    db.add(r)
    db.commit()
    return r


def _pending_hold(db):
    from app.db.models.transaction_hold import TransactionHold
    from app.services.transaction_gate import fingerprint, new_hold_reference

    u = _plain_user(db)
    review = _review_row(db, u)
    h = TransactionHold(reference=new_hold_reference(), user_id=u.id, rail="p2p",
                        amount=Decimal("1000.00"),
                        fingerprint=fingerprint(u.id, "p2p", Decimal("1000.00"), None),
                        source="payment_review", payment_review_id=review.id, status="pending")
    db.add(h)
    db.commit()
    return h


def _case_review_place(db):
    u = _plain_user(db)
    return f"{API}/holds", {"user_id": str(u.id), "reason_code": "fraud_suspected"}


def _case_hold_release(db):
    return f"{API}/holds/{_pending_hold(db).reference}/release", {"reason": "customer confirmed"}


def _case_hold_block(db):
    return f"{API}/holds/{_pending_hold(db).reference}/block", {"reason": "known mule pattern"}


def _case_review_end(db):
    r = _review_row(db, _plain_user(db))
    return f"{API}/payment-reviews/{r.id}/end", {"reason": "cleared"}


def _case_wallet_hold_place(db):
    u = _funded_user(db)
    return f"{API}/wallet-holds", {"user_id": str(u.id), "amount": "100.00",
                                   "reason_code": "transfer_recall", "note": "recall"}


def _case_wallet_hold_release(db):
    from app.db.models.wallet_hold import WalletHold

    u = _funded_user(db)
    h = WalletHold(user_id=u.id, amount=Decimal("100.00"), reason_code="transfer_recall",
                   placed_by=_ops(db).id)
    db.add(h)
    db.commit()
    return f"{API}/wallet-holds/{h.id}", {"reason": "recall settled"}


def _case_flag(db):
    _url, _body = _case_requery(db)
    ref = _url.split("/")[-2]
    return f"{API}/transactions/{ref}/flag", {"flag_type": "suspicious", "reason": "odd timing"}


def _case_note(db):
    u = _plain_user(db)
    return f"{API}/notes", {"target_type": "user", "target_id": str(u.id), "body": "called"}


def _case_clear_business_name(db):
    from app.db.models.qr_pay import QrProfile

    u = _plain_user(db)
    db.add(QrProfile(user_id=u.id, personal_epoch=0, business_epoch=0,
                     business_name="Target Kitchen"))
    db.commit()
    return f"{API}/users/{u.id}/business-name", None


def _case_card_hold(db):
    return f"{API}/cards/{seed_card(db).id}/compliance-freeze", {"reason": "review"}


def _case_card_unhold(db):
    card = seed_card(db, admin_hold="review")
    return f"{API}/cards/{card.id}/compliance-unfreeze", {"reason": "cleared"}


def _case_card_unfund(db):
    card = seed_card(db, held=True, anchor_id=f"c-{uuid.uuid4().hex[:6]}")
    return f"{API}/cards/{card.id}/unfund", {"reason": "return the money"}


def _case_card_report(db):
    r = seed_report(db)
    return f"{API}/card-payment-reports/{r.id}", {"status": "with_anchor"}


# --- AML Task 7: monitoring rules and alerts -------------------------------


def _case_aml_rule_change(db):
    from tests.services.aml._data import seed_rules

    seed_rules(db)
    return f"{API}/aml/rules/R01", {"severity": "high", "reason": "tighten"}


def _case_aml_alert_update(db):
    from app.services.aml.alert_service import AlertCandidate, AlertService

    alert = AlertService.raise_alert(
        db,
        AlertCandidate("R01", _plain_user(db).id, "medium", uuid.uuid4().hex, {}),
        False,
    )
    db.commit()
    return f"{API}/aml/alerts/{alert.id}", {"status": "in_review"}


# --- AML Task 10: watch list and screening ---------------------------------


def _aml_admin(db):
    a = AdminUser(email=f"c{uuid.uuid4().hex[:6]}@x.com", password_hash=hash_password("pw"),
                  full_name="Comp", role=AdminRole.compliance)
    db.add(a)
    db.commit()
    return a


def _case_watchlist_add(db):
    return f"{API}/aml/watchlist", {"kind": "name", "value": "Listed Person",
                                    "list_type": "internal", "note": "police letter",
                                    "reason": "police letter"}


def _case_watchlist_remove(db):
    from app.db.models.watchlist_entry import WatchlistEntry

    e = WatchlistEntry(kind="name", value_key=f"x {uuid.uuid4().hex[:8]}", display="X",
                       list_type="internal", note="n", added_by=_aml_admin(db).id)
    db.add(e)
    db.commit()
    return f"{API}/aml/watchlist/{e.id}/remove", {"reason": "letter withdrawn"}


def _case_screening_resolve(db):
    from app.db.models.screening_result import ScreeningResult

    u = _plain_user(db)
    r = ScreeningResult(subject_type="user", subject_id=str(u.id), user_id=u.id,
                        context="manual", provider="noop", outcome="match", matches=[],
                        resolution="open")
    db.add(r)
    db.commit()
    return f"{API}/aml/screening/{r.id}/resolve", {"resolution": "false_positive",
                                                   "note": "other person"}

def _broadcast_draft(db):
    from app.db.models.broadcast import Broadcast

    admin = db.query(AdminUser).filter_by(email="ops@x.com").one()
    b = Broadcast(type="announcement", title="New cards", body="Cards are here.",
                  created_by=admin.id)
    db.add(b)
    db.commit()
    return f"{API}/broadcasts/{b.id}"


def _case_broadcast_create(db):
    return f"{API}/broadcasts", {"type": "announcement", "title": "New cards",
                                 "body": "Cards are here."}


def _case_broadcast_update(db):
    return _broadcast_draft(db), {"body": "Make a card in the app."}


def _case_broadcast_test(db):
    from app.db.models.user import KycLevel, User

    db.add(User(email="ops@x.com", phone="+2348000009999", full_name="Ops", password_hash="x",
                email_verified=True, kyc_level=KycLevel.tier_0))
    return f"{_broadcast_draft(db)}/test", None


def _case_broadcast_submit(db):
    return f"{_broadcast_draft(db)}/submit", {"reason": "launch day"}


def _case_broadcast_cancel(db):
    return f"{_broadcast_draft(db)}/cancel", {"reason": "plans changed"}


def _open_case(db):
    from app.services.aml.case_service import CaseService

    u = _plain_user(db)
    case = CaseService.open(db, actor=_aml_admin(db), user_id=u.id, source="manual")
    db.commit()
    return case


def _case_alert_to_case(db):
    path, _ = _case_aml_alert_update(db)
    return f"{path}/to-case", {"note": "Looks like layering"}


def _case_case_open(db):
    return f"{API}/aml/cases", {"user_id": str(_plain_user(db).id), "source": "manual"}


def _case_case_patch(db):
    return f"{API}/aml/cases/{_open_case(db).id}", {"status": "investigating",
                                                    "reason": "started review"}


def _case_case_note(db):
    return f"{API}/aml/cases/{_open_case(db).id}/notes", {"body": "a finding"}


def _case_case_link(db):
    from app.db.models.aml_alert import AmlAlert

    case = _open_case(db)
    a = AmlAlert(rule_code="R13", user_id=case.user_id, severity="high",
                 dedupe_key=uuid.uuid4().hex, context={})
    db.add(a)
    db.commit()
    return f"{API}/aml/cases/{case.id}/links", {"link_type": "alert", "target_id": str(a.id)}


def _case_case_attach(db):
    return f"{API}/aml/cases/{_open_case(db).id}/attachments", {
        "__files__": {"file": ("a.pdf", b"%PDF-1.4 test", "application/pdf")}}


def _case_case_suspicion(db):
    return f"{API}/aml/cases/{_open_case(db).id}/suspicion", {"reason": "structuring seen"}


def _case_case_decision(db):
    return f"{API}/aml/cases/{_open_case(db).id}/decision", {
        "decision": "clear", "reason": "salary payments, letter on file"}


def _case_user_risk(db):
    return f"{API}/aml/users/{_plain_user(db).id}/risk", {"rating": "high",
                                                          "reason": "PEP relative found"}


def _case_str_filed(db):
    from datetime import UTC, datetime

    case = _open_case(db)
    case.suspicion_formed_at = datetime.now(UTC)
    db.commit()
    return f"{API}/aml/cases/{case.id}/str-filed", {"str_reference": "GOAML-TEST-1"}


WRITE_CASES = {
    ("POST", "/api/v1/admin/broadcasts"): ("broadcast.created", _case_broadcast_create),
    ("PATCH", "/api/v1/admin/broadcasts/{broadcast_id}"): (
        "broadcast.updated", _case_broadcast_update),
    ("POST", "/api/v1/admin/broadcasts/{broadcast_id}/test"): (
        "broadcast.tested", _case_broadcast_test),
    ("POST", "/api/v1/admin/broadcasts/{broadcast_id}/submit"): (
        "approval.requested", _case_broadcast_submit),
    ("POST", "/api/v1/admin/broadcasts/{broadcast_id}/cancel"): (
        "broadcast.cancelled", _case_broadcast_cancel),
    ("PUT", "/api/v1/admin/aml/rules/{code}"): ("approval.requested", _case_aml_rule_change),
    ("PATCH", "/api/v1/admin/aml/alerts/{alert_id}"): (
        "aml.alert.update", _case_aml_alert_update),
    ("POST", "/api/v1/admin/aml/cases/{case_id}/str-filed"): ("case.str_filed", _case_str_filed),
    ("POST", "/api/v1/admin/aml/cases"): ("case.open", _case_case_open),
    ("POST", "/api/v1/admin/aml/alerts/{alert_id}/to-case"): ("case.open", _case_alert_to_case),
    ("PATCH", "/api/v1/admin/aml/cases/{case_id}"): ("case.update", _case_case_patch),
    ("POST", "/api/v1/admin/aml/cases/{case_id}/notes"): ("case.note", _case_case_note),
    ("POST", "/api/v1/admin/aml/cases/{case_id}/links"): ("case.link", _case_case_link),
    ("POST", "/api/v1/admin/aml/cases/{case_id}/attachments"): (
        "case.attachment", _case_case_attach),
    ("POST", "/api/v1/admin/aml/cases/{case_id}/suspicion"): (
        "case.suspicion_formed", _case_case_suspicion),
    ("POST", "/api/v1/admin/aml/cases/{case_id}/decision"): ("case.decide", _case_case_decision),
    ("POST", "/api/v1/admin/aml/users/{user_id}/risk"): ("user.risk_rating", _case_user_risk),
    ("POST", "/api/v1/admin/aml/watchlist"): ("approval.requested", _case_watchlist_add),
    ("POST", "/api/v1/admin/aml/watchlist/{entry_id}/remove"): (
        "approval.requested", _case_watchlist_remove),
    ("POST", "/api/v1/admin/aml/screening/{result_id}/resolve"): (
        "screening.resolve", _case_screening_resolve),
    ("POST", "/api/v1/admin/businesses/{business_id}/claim"): ("business.claim", _case_business_claim),
    ("POST", "/api/v1/admin/businesses/{business_id}/request-changes"): (
        "business.request_changes", _case_business_changes),
    ("POST", "/api/v1/admin/businesses/{business_id}/reject"): ("business.reject", _case_business_reject),
    ("POST", "/api/v1/admin/businesses/{business_id}/approve"): (
        "business.approve", _case_business_approve),
    ("POST", "/api/v1/admin/businesses/{business_id}/officers/{officer_id}/screening"): (
        "business.screening_decision", _case_business_screening),
    ("POST", "/api/v1/admin/businesses/{business_id}/screening"): (
        "business.screening_decision",
        _case_business_name_screening,
    ),
    ("POST", "/api/v1/admin/businesses/{business_id}/rescreen"): (
        "business.rescreen",
        _case_business_rescreen,
    ),
    ("POST", "/api/v1/admin/businesses/{business_id}/risk-rating"): (
        "business.risk_rating",
        _case_business_risk,
    ),
    ("POST", "/api/v1/admin/businesses/{business_id}/suspend"): (
        "business.suspend",
        _case_business_suspend,
    ),
    ("POST", "/api/v1/admin/businesses/{business_id}/reactivate"): (
        "business.reactivate",
        _case_business_reactivate,
    ),
    ("POST", "/api/v1/admin/businesses/{business_id}/complete-review"): (
        "business.complete_review",
        _case_business_complete_review,
    ),
    ("POST", "/api/v1/admin/admins"): ("admin.create", _case_admin_create),
    ("PATCH", "/api/v1/admin/admins/{admin_id}"): ("approval.requested", _case_admin_update),
    ("POST", "/api/v1/admin/approvals"): ("approval.requested", _case_approval_create),
    ("POST", "/api/v1/admin/approvals/{approval_id}/approve"): (
        ("approval.approved", "setting.change"), _case_approval_approve),
    ("POST", "/api/v1/admin/approvals/{approval_id}/reject"): (
        "approval.rejected", _case_approval_reject),
    ("PUT", "/api/v1/admin/settings/{key}"): ("approval.requested", _case_setting_put),
    ("PUT", "/api/v1/admin/rewards/cashback/{service_key}"): (
        "approval.requested", _case_cashback_change),
    ("POST", "/api/v1/admin/refunds/{reference}/trigger"): ("refund.trigger", _case_refund),
    ("POST", "/api/v1/admin/users/{user_id}/resend-verification-email"): (
        "user.resend_verification", _case_resend),
    ("POST", "/api/v1/admin/transactions/{reference}/requery"): ("transaction.requery", _case_requery),
    ("POST", "/api/v1/admin/anchor/book-transfers/{transfer_id}/retry"): (
        "anchor.book_transfer_retry", _case_retry),
    ("POST", "/api/v1/admin/anchor/drifts/{drift_id}/acknowledge"): (
        "anchor.drift_acknowledge", _case_drift),
    ("POST", "/api/v1/admin/transfer-reports/{report_id}/resolve"): (
        "transfer_report.resolve", _case_report),
    ("POST", "/api/v1/admin/transfer-reports/{report_id}/status"): (
        "transfer_report.status", _case_report_status),
    ("POST", "/api/v1/admin/transfer-reports/{report_id}/contact-recipient"): (
        "transfer_report.contact_recipient", _case_report_contact),
    ("POST", "/api/v1/admin/transfer-reports/{report_id}/hold"): (
        ("funds.hold", "transfer_report.hold"), _case_report_hold),
    ("POST", "/api/v1/admin/transfer-reports/{report_id}/decision"): (
        "transfer_report.decision", _case_report_decision),
    ("PATCH", "/api/v1/admin/users/{user_id}"): ("user.update", _case_update_user),
    ("POST", "/api/v1/admin/users/{user_id}/restrict"): ("user.restrict", _case_restrict),
    ("POST", "/api/v1/admin/users/{user_id}/suspend"): ("user.suspend", _case_suspend),
    ("POST", "/api/v1/admin/users/{user_id}/reactivate"): ("user.reactivate", _case_reactivate),
    ("POST", "/api/v1/admin/users/{user_id}/close"): ("approval.requested", _case_close),
    ("POST", "/api/v1/admin/users/{user_id}/revoke-sessions"): (
        "user.revoke_sessions", _case_revoke),
    ("POST", "/api/v1/admin/holds"): ("payment.review.place", _case_review_place),
    ("POST", "/api/v1/admin/holds/{hold_ref}/release"): ("payment.release", _case_hold_release),
    ("POST", "/api/v1/admin/holds/{hold_ref}/block"): ("payment.block", _case_hold_block),
    ("POST", "/api/v1/admin/payment-reviews/{review_id}/end"): (
        "payment.review.end", _case_review_end),
    ("POST", "/api/v1/admin/wallet-holds"): ("funds.hold", _case_wallet_hold_place),
    ("DELETE", "/api/v1/admin/wallet-holds/{hold_id}"): ("funds.release", _case_wallet_hold_release),
    ("POST", "/api/v1/admin/transactions/{reference}/flag"): ("tx.flag", _case_flag),
    ("POST", "/api/v1/admin/notes"): ("note.add", _case_note),
    ("DELETE", "/api/v1/admin/users/{user_id}/business-name"): (
        "user.business_name_clear", _case_clear_business_name),
    ("POST", "/api/v1/admin/cards/{card_id}/compliance-freeze"): (
        "card.compliance_freeze", _case_card_hold),
    ("POST", "/api/v1/admin/cards/{card_id}/compliance-unfreeze"): (
        "card.compliance_unfreeze", _case_card_unhold),
    ("POST", "/api/v1/admin/cards/{card_id}/unfund"): ("approval.requested", _case_card_unfund),
    ("PATCH", "/api/v1/admin/card-payment-reports/{report_id}"): (
        "card_report.update", _case_card_report),
}

# Auth routes audit themselves in dedicated tests (below and in test_admin_login_2fa.py).
AUTH_WRITE_ROUTES = {
    ("POST", "/api/v1/admin/login"),
    ("POST", "/api/v1/admin/logout"),
    ("POST", "/api/v1/admin/login/2fa"),
    ("POST", "/api/v1/admin/2fa/enrol/start"),
    ("POST", "/api/v1/admin/2fa/enrol/confirm"),
    ("POST", "/api/v1/admin/2fa/step-up"),
}


def _admin_write_routes():
    out = set()
    for r in app.routes:
        path = getattr(r, "path", "")
        if not path.startswith("/api/v1/admin"):
            continue
        for m in getattr(r, "methods", None) or ():
            if m in ("POST", "PUT", "PATCH", "DELETE"):
                out.add((m, path))
    return out


def test_fixture_table_covers_every_admin_write_route():
    """A new admin write route without an audit case fails here."""
    assert _admin_write_routes() - AUTH_WRITE_ROUTES == set(WRITE_CASES)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", sorted(WRITE_CASES))
async def test_every_admin_write_route_writes_audit_row(admin_ctx, login_admin, key):
    client, db, _ = admin_ctx
    app.dependency_overrides[get_email_provider] = lambda: FakeEmailClient()
    csrf = await login_admin()
    action, builder = WRITE_CASES[key]
    url, body = builder(db)
    before_ids = {r.id for r in _rows(db)}

    if isinstance(body, dict) and "__files__" in body:  # a multipart upload route
        r = await client.request(
            key[0], url, files=body["__files__"], headers={"X-CSRF-Token": csrf}
        )
    else:
        r = await client.request(key[0], url, json=body, headers={"X-CSRF-Token": csrf})
    assert r.status_code in (200, 201, 202), r.text

    new = [x for x in _rows(db) if x.id not in before_ids]
    assert [x.action for x in new] == ([action] if isinstance(action, str) else list(action))
    row = new[0]
    admin = db.query(AdminUser).filter_by(email="ops@x.com").one()
    assert row.actor_admin_id == admin.id and row.actor_email == "ops@x.com"
    assert row.actor_role == "superadmin"
    assert row.target_type and row.target_id
    assert AdminAuditService.verify_chain(db).ok is True


@pytest.mark.asyncio
async def test_audit_failure_rolls_back_action(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    u = _plain_user(db)
    with patch.object(AdminAuditService, "record", side_effect=RuntimeError("audit down")):
        with pytest.raises(RuntimeError):
            await client.patch(
                f"{API}/users/{u.id}", json={"full_name": "Should Not Stick"},
                headers={"X-CSRF-Token": csrf},
            )
    db.expire_all()
    assert db.get(User, u.id).full_name == "Target Person"


@pytest.mark.asyncio
async def test_audit_failure_rolls_back_drift_acknowledge(admin_ctx, login_admin):
    from app.db.models.anchor_balance_drift import AnchorBalanceDrift, DriftStatus

    client, db, _ = admin_ctx
    csrf = await login_admin()
    d = _drift(db, _drift_user(db))
    with patch.object(AdminAuditService, "record", side_effect=RuntimeError("audit down")):
        with pytest.raises(RuntimeError):
            await client.post(
                f"{API}/anchor/drifts/{d.id}/acknowledge", json={"note": "checked it"},
                headers={"X-CSRF-Token": csrf},
            )
    db.expire_all()
    assert db.get(AnchorBalanceDrift, d.id).status is DriftStatus.open


@pytest.mark.asyncio
async def test_audit_failure_blocks_refund(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    u = _seed_target_user(db)
    tx = _seed_failed_bill_tx(db, u.id)
    with patch.object(AdminAuditService, "record", side_effect=RuntimeError("audit down")):
        with pytest.raises(RuntimeError):
            await client.post(
                f"{API}/refunds/{tx.reference}/trigger", json={"reason": "stuck on provider"},
                headers={"X-CSRF-Token": csrf},
            )
    db.expire_all()
    refunds = db.query(Transaction).filter(Transaction.type == TransactionType.refund).count()
    assert refunds == 0
    assert db.get(Transaction, tx.id).status is TransactionStatus.failed


@pytest.mark.asyncio
async def test_user_update_audit_masks_pii_and_stores_reason(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    u = _plain_user(db)
    old_email = u.email
    r = await client.patch(
        f"{API}/users/{u.id}",
        json={"email": "brand.new@example.com", "reason": "customer asked by phone"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 200, r.text
    row = [x for x in _rows(db) if x.action == "user.update"][0]
    blob = str(row.before) + str(row.after)
    assert old_email not in blob and "brand.new@example.com" not in blob
    assert row.before["email"].count("***") >= 1 and "~" in row.after["email"]
    assert row.reason == "customer asked by phone"


@pytest.mark.asyncio
async def test_login_success_logout_and_failure_recorded(admin_ctx, monkeypatch):
    from app.core.config import settings

    # the session cookie is Secure; let the plain-http test client send it back
    monkeypatch.setattr(settings, "ADMIN_COOKIE_SECURE", False)
    client, db, _ = admin_ctx
    admin = AdminUser(email="ops@x.com", password_hash=hash_password("x" * 16), full_name="Ops")
    db.add(admin)
    db.commit()

    bad = await client.post(f"{API}/login", json={"email": "ops@x.com", "password": "wrong"})
    assert bad.status_code == 401
    ghost = await client.post(f"{API}/login", json={"email": "ghost@x.com", "password": "wrong"})
    assert ghost.status_code == 401
    ok = await client.post(f"{API}/login", json={"email": "ops@x.com", "password": ("x" * 16)})
    assert ok.status_code == 200
    out = await client.post(f"{API}/logout", headers={"X-CSRF-Token": ok.json()["data"]["csrf_token"]})
    assert out.status_code == 200

    rows = _rows(db)
    assert [x.action for x in rows] == [
        "admin.login_failed", "admin.login_failed", "admin.login", "admin.logout",
    ]
    known, unknown, login, logout = rows
    # failures never store the typed password; the email is masked
    assert "wrong" not in str(known.after) + str(unknown.after) + str(known.reason)
    assert "ghost@x.com" not in str(unknown.after) and "ops@x.com" not in str(known.after)
    # the actor of a failed login is unauthenticated; a known email is the target
    assert known.actor_admin_id is None and known.target_id == str(admin.id)
    assert unknown.actor_admin_id is None and unknown.target_id is None
    assert login.actor_admin_id == admin.id and logout.actor_admin_id == admin.id
    assert AdminAuditService.verify_chain(db).ok is True


@pytest.mark.asyncio
async def test_disabled_admin_login_recorded(admin_ctx):
    client, db, _ = admin_ctx
    a = AdminUser(email="off@x.com", password_hash=hash_password("x" * 16),
                  full_name="Off", is_active=False)
    db.add(a)
    db.commit()
    r = await client.post(f"{API}/login", json={"email": "off@x.com", "password": ("x" * 16)})
    assert r.status_code == 403
    assert [x.action for x in _rows(db)] == ["admin.login_blocked"]


@pytest.mark.asyncio
async def test_logout_without_session_writes_nothing(admin_ctx):
    client, db, _ = admin_ctx
    r = await client.post(f"{API}/logout")
    assert r.status_code == 200
    assert _rows(db) == []


@pytest.mark.asyncio
async def test_user_detail_view_is_audited_but_not_the_list(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    u = _plain_user(db)
    assert (await client.get(f"{API}/users")).status_code == 200
    assert _rows(db) == []
    assert (await client.get(f"{API}/users/{u.id}")).status_code == 200
    rows = _rows(db)
    assert [x.action for x in rows] == ["user.view"]
    assert rows[0].target_type == "user" and rows[0].target_id == str(u.id)
    # an unknown user is not audited
    assert (await client.get(f"{API}/users/{uuid.uuid4()}")).status_code == 404
    assert len(_rows(db)) == 1


@pytest.mark.asyncio
async def test_audit_log_list_filters_and_shape(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    u = _plain_user(db)
    await client.get(f"{API}/users/{u.id}")
    await client.patch(f"{API}/users/{u.id}", json={"full_name": "Renamed Person"},
                       headers={"X-CSRF-Token": csrf})

    r = await client.get(f"{API}/audit-log")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["total"] == 2 and data["limit"] == 50 and data["offset"] == 0
    first = data["items"][0]
    assert first["action"] == "user.update"  # newest first
    assert {"id", "occurred_at", "actor", "action", "target_type", "target_id", "before", "after",
            "reason", "ip_address", "request_id", "prev_hash", "row_hash"} <= set(first)
    assert first["actor"]["email"] == "ops@x.com" and first["actor"]["role"] == "superadmin"

    r = await client.get(f"{API}/audit-log", params={"action": "user.view"})
    assert [i["action"] for i in r.json()["data"]["items"]] == ["user.view"]
    r = await client.get(f"{API}/audit-log", params={"target_type": "user", "target_id": str(u.id)})
    assert r.json()["data"]["total"] == 2
    admin = db.query(AdminUser).one()
    r = await client.get(f"{API}/audit-log", params={"actor": str(admin.id), "limit": 1, "offset": 1})
    assert len(r.json()["data"]["items"]) == 1 and r.json()["data"]["total"] == 2
    r = await client.get(f"{API}/audit-log", params={"from": "2999-01-01T00:00:00Z"})
    assert r.json()["data"]["total"] == 0
    r = await client.get(f"{API}/audit-log", params={"actor": "not-a-uuid"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_FILTER"


@pytest.mark.asyncio
async def test_audit_log_verify_endpoint_reports_chain_and_break(admin_ctx, login_admin):
    from sqlalchemy import text

    client, db, _ = admin_ctx
    csrf = await login_admin()
    u = _plain_user(db)
    for n in ("A One", "B Two", "C Three"):
        await client.patch(f"{API}/users/{u.id}", json={"full_name": n},
                           headers={"X-CSRF-Token": csrf})
    r = await client.get(f"{API}/audit-log/verify")
    assert r.status_code == 200
    assert r.json()["data"] == {"ok": True, "first_break_id": None, "checked": 3}

    victim = _rows(db)[1]
    db.execute(text("UPDATE admin_audit_log SET action = 'tampered' WHERE id = :i"), {"i": victim.id})
    db.commit()
    r = await client.get(f"{API}/audit-log/verify")
    assert r.json()["data"] == {"ok": False, "first_break_id": victim.id, "checked": 2}  # rows examined up to the break


@pytest.mark.asyncio
async def test_audit_log_endpoints_require_admin(admin_ctx):
    client, _, _ = admin_ctx
    assert (await client.get(f"{API}/audit-log")).status_code == 401
    assert (await client.get(f"{API}/audit-log/verify")).status_code == 401


@pytest.mark.asyncio
async def test_logout_revokes_session_even_if_audit_write_fails(admin_ctx, login_admin):
    from app.core.config import settings

    client, db, redis = admin_ctx
    await login_admin()
    sid = client.cookies.get(settings.ADMIN_SESSION_COOKIE_NAME)
    assert await redis.get(f"admin_session:{sid}") is not None
    with patch.object(AdminAuditService, "record", side_effect=RuntimeError("audit down")):
        r = await client.post(f"{API}/logout")
    assert r.status_code == 200
    assert await redis.get(f"admin_session:{sid}") is None  # session is gone
    assert _rows(db) == []  # and nothing was half-written


# --- requery: audit first, outcome second -----------------------------------


@pytest.mark.asyncio
async def test_requery_in_flight_writes_start_and_result_rows(admin_ctx, login_admin):
    from tests.api.test_admin_requery import (
        _delivered,
        _override_vtpass,
        _seed_bill_tx,
        _seed_user,
        _seed_wallet,
        _StubVTPass,
    )

    client, db, _ = admin_ctx
    csrf = await login_admin()
    u = _seed_user(db)
    _seed_wallet(db, u.id, balance=Decimal("0.00"))
    tx = _seed_bill_tx(db, u.id)
    stub = _StubVTPass()
    stub.set_response(tx.reference, _delivered(tx.reference, tx.amount))
    _override_vtpass(stub)
    r = await client.post(f"{API}/transactions/{tx.reference}/requery", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200, r.text
    assert [x.action for x in _rows(db)] == ["transaction.requery", "transaction.requery_result"]
    assert _rows(db)[1].after["status"] == "success"
    assert AdminAuditService.verify_chain(db).ok is True


@pytest.mark.asyncio
async def test_requery_audit_failure_means_provider_never_called(admin_ctx, login_admin):
    from tests.api.test_admin_requery import (
        _override_vtpass,
        _seed_bill_tx,
        _seed_user,
        _seed_wallet,
        _StubVTPass,
    )

    client, db, _ = admin_ctx
    csrf = await login_admin()
    u = _seed_user(db)
    _seed_wallet(db, u.id, balance=Decimal("0.00"))
    tx = _seed_bill_tx(db, u.id)
    _override_vtpass(_StubVTPass())  # raises AssertionError if requery() is reached
    with patch.object(AdminAuditService, "record", side_effect=RuntimeError("audit down")):
        with pytest.raises(RuntimeError):
            await client.post(
                f"{API}/transactions/{tx.reference}/requery", headers={"X-CSRF-Token": csrf}
            )
    db.expire_all()
    assert db.get(Transaction, tx.id).status is TransactionStatus.processing


# --- the remaining write routes roll back when the audit insert fails --------


@pytest.mark.asyncio
async def test_audit_failure_rolls_back_retry_and_report_resolve(admin_ctx, login_admin):
    from app.db.models._enums import TransferReportStatus
    from app.db.models.transfer_report import TransferReport

    client, db, _ = admin_ctx
    csrf = await login_admin()
    row = _book_row(db, _book_user(db))
    before_next = row.next_attempt_at
    _a, _b, r1, _r2 = _seed_reports(db)
    with patch.object(AdminAuditService, "record", side_effect=RuntimeError("audit down")):
        with pytest.raises(RuntimeError):
            await client.post(f"{API}/anchor/book-transfers/{row.id}/retry",
                              headers={"X-CSRF-Token": csrf})
        with pytest.raises(RuntimeError):
            await client.post(f"{API}/transfer-reports/{r1.id}/resolve",
                              json={"resolution_note": "should not stick"},
                              headers={"X-CSRF-Token": csrf})
    db.expire_all()
    assert db.get(TransferReport, r1.id).status is TransferReportStatus.open
    assert db.get(type(row), row.id).next_attempt_at == before_next


@pytest.mark.asyncio
async def test_login_audit_failure_means_no_session(admin_ctx, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "ADMIN_COOKIE_SECURE", False)
    client, db, redis = admin_ctx
    db.add(AdminUser(email="ops@x.com", password_hash=hash_password("x" * 16), full_name="Ops"))
    db.commit()
    with patch.object(AdminAuditService, "record", side_effect=RuntimeError("audit down")):
        with pytest.raises(RuntimeError):
            await client.post(f"{API}/login", json={"email": "ops@x.com", "password": ("x" * 16)})
    assert [k async for k in redis.scan_iter("admin_session:*")] == []
    assert settings.ADMIN_SESSION_COOKIE_NAME not in client.cookies


@pytest.mark.asyncio
async def test_verify_endpoint_default_window_and_rate_limit_declared(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    u = _plain_user(db)
    for n in ("A One", "B Two", "C Three"):
        await client.patch(f"{API}/users/{u.id}", json={"full_name": n},
                           headers={"X-CSRF-Token": csrf})
    r = await client.get(f"{API}/audit-log/verify", params={"limit": 2})
    assert r.json()["data"] == {"ok": True, "first_break_id": None, "checked": 2}
    r = await client.get(f"{API}/audit-log/verify", params={"limit": 0})
    assert r.status_code == 422
