"""STR data package and CTR style export (AML plan 4.5, Task 11).

The STR package is what the compliance officer files with the NFIU (goAML).
v1 is a structured JSON package plus a printable HTML summary; the goAML XML
adapter waits for the NFIU schema and registration (Anchor Q2).

PII: the BVN is always masked (last 4 only). Phone, email, date of birth and
address are shown in full only to an admin whose role may see full customer
details (``users.view``); otherwise they are masked. Account numbers of
counterparties come from the transaction facts mask (last 4). Every export is
an audited action. Nothing here is customer facing.
"""

from __future__ import annotations

import html
import re
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.db.models.admin_note import AdminNote
from app.db.models.admin_user import AdminUser
from app.db.models.aml_alert import AmlAlert
from app.db.models.aml_case import AmlCase, AmlCaseEvent, AmlCaseLink
from app.db.models.business import Business
from app.db.models.business_account import BusinessAccount
from app.db.models.business_ledger_entry import BusinessLedgerEntry
from app.db.models.transaction import Transaction
from app.db.models.transaction_fact import TransactionFact
from app.db.models.transaction_hold import PaymentReview, TransactionHold
from app.db.models.user import User
from app.db.models.user_access_event import UserAccessEvent
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_permissions import has_permission
from app.services.aml.case_service import CaseError, CaseService, str_due_at
from app.services.app_setting_service import AppSettingService
from app.utils.masking import mask_phone

CTR_THRESHOLD = Decimal("5000000.00")  # individuals, plan 4.5 and section 3.1
CTR_BUSINESS_THRESHOLD = Decimal("10000000.00")  # business accounts (B11)
CTR_MAX_DAYS = 92
CTR_MAX_ROWS = 5000
TX_WINDOW_DAYS = 180  # transactions in the package: the 180 days before the case


class ReportError(Exception):
    def __init__(self, code: str, status: int, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.code, self.status, self.message, self.details = code, status, message, details or {}


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat()


def _money(v) -> str:
    return str(Decimal(v or 0).quantize(Decimal("0.01")))


def _enum(v) -> str | None:
    return getattr(v, "value", v)


def mask_bvn(user: User) -> str | None:
    if not user.bvn_ciphertext:
        return None
    try:
        from app.core.pii_crypto import decrypt_pii  # noqa: PLC0415

        digits = decrypt_pii(user.bvn_ciphertext)
    except Exception:  # noqa: BLE001 - never fail the export over a key problem
        return "on file"
    return "*******" + digits[-4:] if len(digits) >= 4 else "on file"


def _mask_email(email: str | None) -> str | None:
    if not email or "@" not in email:
        return None
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}"


def reporting_entity(db: Session) -> dict:
    s = AppSettingService(db=db)
    return {
        "name": s.get_str("aml_reporting_entity_name", default="Timpbills"),
        "registration_number": s.get_str("aml_reporting_entity_rc", default="") or None,
        "compliance_officer": s.get_str("aml_compliance_officer", default="") or None,
        "partner_bank": s.get_str("anchor_partner_bank_name", default="") or None,
    }


def _subject(user: User, *, full_pii: bool) -> dict:
    return {
        "user_id": str(user.id),
        "full_name": user.full_name,
        "bvn": mask_bvn(user),
        "kyc_tier": _enum(user.kyc_level),
        "date_of_birth": (
            user.date_of_birth.isoformat() if full_pii and user.date_of_birth else None
        ),
        "address": user.address if full_pii else ("on file" if user.address else None),
        "phone": user.phone if full_pii else (mask_phone(user.phone) if user.phone else None),
        "email": user.email if full_pii else _mask_email(user.email),
        "access_state": _enum(user.access_state),
        "aml_risk_rating": user.aml_risk_rating,
        "account_opened_at": _iso(getattr(user, "created_at", None)),
        "pii": "full" if full_pii else "masked",
    }


def _transactions(db: Session, user_id: UUID, since: datetime, linked: set[str]) -> list[dict]:
    rows = (
        db.query(Transaction, TransactionFact)
        .outerjoin(TransactionFact, TransactionFact.transaction_id == Transaction.id)
        .filter(Transaction.user_id == user_id)
        .filter((Transaction.created_at >= since) | (Transaction.reference.in_(linked or {""})))
        .order_by(Transaction.created_at)
        .limit(2000)
        .all()
    )
    return [
        {
            "date": _iso(tx.created_at),
            "reference": tx.reference,
            "type": _enum(tx.type),
            "status": _enum(tx.status),
            "amount": _money(tx.amount),
            "currency": tx.currency,
            "direction": fact.direction if fact else None,
            "counterparty_name": fact.counterparty_name if fact else None,
            "counterparty_account": fact.counterparty_mask if fact else None,
            "linked_to_case": tx.reference in linked,
        }
        for tx, fact in rows
    ]


def str_package(db: Session, *, actor: AdminUser, case_id: UUID | str, request: Any = None) -> dict:
    """The STR data package for one case. Audited (``case.str_export``);
    the caller commits."""
    case: AmlCase = CaseService.get(db, case_id)
    user = db.get(User, case.user_id)
    if user is None:
        raise CaseError("USER_NOT_FOUND", 404, "User not found")
    full_pii = has_permission(actor.role, "users.view")
    links = db.query(AmlCaseLink).filter(AmlCaseLink.case_id == case.id).all()
    linked_tx = {lk.target_id for lk in links if lk.link_type == "transaction"}
    alert_ids = [UUID(lk.target_id) for lk in links if lk.link_type == "alert"]
    created = case.created_at if case.created_at.tzinfo else case.created_at.replace(tzinfo=UTC)
    since = created - timedelta(days=TX_WINDOW_DAYS)

    alerts = (
        db.query(AmlAlert).filter(AmlAlert.id.in_(alert_ids)).order_by(AmlAlert.created_at).all()
        if alert_ids
        else []
    )
    notes = (
        db.query(AdminNote)
        .filter(AdminNote.target_type == "case", AdminNote.target_id == str(case.id))
        .order_by(AdminNote.created_at)
        .all()
    )
    holds = (
        db.query(TransactionHold)
        .filter(TransactionHold.user_id == user.id, TransactionHold.created_at >= since)
        .order_by(TransactionHold.created_at)
        .all()
    )
    reviews = (
        db.query(PaymentReview)
        .filter(PaymentReview.user_id == user.id)
        .order_by(PaymentReview.created_at)
        .all()
    )
    access = (
        db.query(UserAccessEvent)
        .filter(UserAccessEvent.user_id == user.id)
        .order_by(UserAccessEvent.created_at)
        .all()
    )
    events = (
        db.query(AmlCaseEvent)
        .filter(AmlCaseEvent.case_id == case.id)
        .order_by(AmlCaseEvent.created_at)
        .all()
    )
    package = {
        "format": "timpbills-str-package/1",
        "generated_at": datetime.now(UTC).isoformat(),
        "reporting_entity": reporting_entity(db),
        "case": {
            "id": str(case.id),
            "case_number": case.case_number,
            "status": case.status,
            "source": case.source,
            "priority": case.priority,
            "opened_at": _iso(case.created_at),
            "decision": case.decision,
            "decision_reason": case.decision_reason,
            "decided_at": _iso(case.decided_at),
            "suspicion_formed_at": _iso(case.suspicion_formed_at),
            "str_due_at": str_due_at(case),
            "str_reference": case.str_reference,
            "str_filed_at": _iso(case.str_filed_at),
        },
        "subject": _subject(user, full_pii=full_pii),
        "narrative": [
            {"at": _iso(n.created_at), "author_id": str(n.author_id), "text": n.body} for n in notes
        ],
        "transactions": _transactions(db, user.id, since, linked_tx),
        "alerts": [
            {
                "id": str(a.id),
                "rule_code": a.rule_code,
                "severity": a.severity,
                "status": a.status,
                "created_at": _iso(a.created_at),
                "context": a.context or {},
            }
            for a in alerts
        ],
        "actions": {
            "holds": [
                {
                    "reference": h.reference,
                    "rail": h.rail,
                    "amount": _money(h.amount),
                    "source": h.source,
                    "rule_code": h.rule_code,
                    "status": h.status,
                    "created_at": _iso(h.created_at),
                    "decided_at": _iso(h.decided_at),
                }
                for h in holds
            ],
            "payment_reviews": [
                {
                    "reason_code": r.reason_code,
                    "min_amount": _money(r.min_amount),
                    "created_at": _iso(r.created_at),
                    "ends_at": _iso(r.ends_at),
                    "ended_at": _iso(r.ended_at),
                }
                for r in reviews
            ],
            "access_changes": [
                {
                    "from_state": _enum(e.from_state),
                    "to_state": _enum(e.to_state),
                    "reason_code": e.reason_code,
                    "case_id": str(e.case_id) if e.case_id else None,
                    "at": _iso(e.created_at),
                }
                for e in access
            ],
        },
        "timeline": [
            {
                "kind": e.kind,
                "actor_id": str(e.actor_id) if e.actor_id else None,
                "at": _iso(e.created_at),
                "detail": e.detail or {},
            }
            for e in events
        ],
    }
    AdminAuditService.record(
        db,
        actor=actor,
        action="case.str_export",
        target_type="aml_case",
        target_id=str(case.id),
        after={
            "pii": "full" if full_pii else "masked",
            "transactions": len(package["transactions"]),
            "alerts": len(package["alerts"]),
        },
        request=request,
    )
    return package


def render_html(package: dict) -> str:
    """A printable summary of the package. Every value is HTML escaped."""

    def e(v) -> str:
        return html.escape("" if v is None else str(v))

    def rows(items: list[dict], cols: list[str]) -> str:
        head = "".join(f"<th>{e(c)}</th>" for c in cols)
        body = "".join(
            "<tr>" + "".join(f"<td>{e(it.get(c))}</td>" for c in cols) + "</tr>" for it in items
        )
        return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"

    c, s, ent = package["case"], package["subject"], package["reporting_entity"]
    parts = [
        "<!DOCTYPE html><html><head><meta charset='utf-8'>",
        f"<title>STR package {e(c['case_number'])}</title>",
        "<style>body{font-family:sans-serif;font-size:12px}table{border-collapse:collapse;"
        "width:100%}td,th{border:1px solid #999;padding:3px;text-align:left}</style>",
        "</head><body>",
        f"<h1>STR data package: {e(c['case_number'])}</h1>",
        f"<p>Reporting entity: {e(ent['name'])}. Generated {e(package['generated_at'])}.</p>",
        "<h2>Case</h2>",
        rows(
            [c],
            [
                "status",
                "decision",
                "decision_reason",
                "suspicion_formed_at",
                "str_due_at",
                "str_reference",
            ],
        ),
        "<h2>Subject</h2>",
        rows([s], ["full_name", "bvn", "kyc_tier", "date_of_birth", "address", "phone", "email"]),
        "<h2>Narrative</h2>",
        rows(package["narrative"], ["at", "text"]),
        "<h2>Transactions</h2>",
        rows(
            package["transactions"],
            [
                "date",
                "reference",
                "type",
                "direction",
                "amount",
                "counterparty_name",
                "counterparty_account",
                "status",
            ],
        ),
        "<h2>Alerts</h2>",
        rows(package["alerts"], ["created_at", "rule_code", "severity", "status"]),
        "<h2>Actions taken</h2>",
        rows(
            package["actions"]["holds"], ["created_at", "reference", "amount", "source", "status"]
        ),
        rows(package["actions"]["access_changes"], ["at", "from_state", "to_state", "reason_code"]),
        "<h2>Timeline</h2>",
        rows(package["timeline"], ["at", "kind"]),
        "</body></html>",
    ]
    return "".join(parts)


# A goAML reference: letters, digits and simple separators only.
_STR_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ./_-]*")


def record_str_filed(
    db: Session, *, actor: AdminUser, case_id: UUID | str, str_reference: str, request: Any = None
) -> AmlCase:
    """Type in the goAML reference after filing. Once only; allowed on a
    closed case (filing usually follows the decision). Flushes."""
    ref = (str_reference or "").strip()
    if not 3 <= len(ref) <= 64 or not _STR_REF.fullmatch(ref):
        raise CaseError("STR_REFERENCE_INVALID", 422, "Enter the reference you got when filing.")
    case = CaseService.get(db, case_id, lock=True)
    if case.str_filed_at is not None:
        raise CaseError(
            "STR_ALREADY_FILED",
            409,
            "This case already has a filed STR.",
            {"str_reference": case.str_reference},
        )
    if case.suspicion_formed_at is None:
        # The 24 h clock must have been started when suspicion formed. Filling
        # it in now would make a late filing look on time.
        raise CaseError(
            "SUSPICION_NOT_FORMED",
            409,
            "Record when suspicion formed before recording the STR.",
        )
    now = datetime.now(UTC)
    case.str_reference = ref
    case.str_filed_at = now
    case.updated_at = now
    db.add(
        AmlCaseEvent(
            case_id=case.id,
            kind="str_filed",
            actor_id=actor.id,
            detail={"str_reference": ref},
            created_at=now,
        )
    )
    AdminAuditService.record(
        db,
        actor=actor,
        action="case.str_filed",
        target_type="aml_case",
        target_id=str(case.id),
        after={"str_reference": ref, "str_filed_at": now.isoformat()},
        request=request,
    )
    db.flush()
    return case


# ── CTR style export ──────────────────────────────────────────────────────


def ctr_rows(
    db: Session, *, actor: AdminUser, date_from: date, date_to: date, request: Any = None
) -> dict:
    """Every successful single movement of NGN 5,000,000 or more on a personal
    account, and of NGN 10,000,000 or more on a business account (both
    inclusive), between ``date_from`` and ``date_to`` (both inclusive, UTC
    days), for compliance to judge. A merchant payment large enough shows
    twice: on the payer and on the business that received it. Audited
    (``aml.ctr_export``); the caller commits."""
    if date_to < date_from:
        raise ReportError("INVALID_RANGE", 400, "The end date is before the start date.")
    if (date_to - date_from).days + 1 > CTR_MAX_DAYS:
        raise ReportError(
            "INVALID_RANGE", 400, f"Choose at most {CTR_MAX_DAYS} days.", {"max_days": CTR_MAX_DAYS}
        )
    from app.db.models._enums import TransactionStatus  # noqa: PLC0415

    start = datetime.combine(date_from, time.min, tzinfo=UTC)
    end = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=UTC)
    rows = (
        db.query(Transaction, TransactionFact, User)
        .join(User, User.id == Transaction.user_id)
        .outerjoin(TransactionFact, TransactionFact.transaction_id == Transaction.id)
        .filter(
            Transaction.amount >= CTR_THRESHOLD,
            Transaction.status == TransactionStatus.success,
            Transaction.created_at >= start,
            Transaction.created_at < end,
        )
        .order_by(Transaction.created_at)
        .limit(CTR_MAX_ROWS + 1)
        .all()
    )
    items = [
        {
            "date": _iso(tx.created_at),
            "reference": tx.reference,
            "type": _enum(tx.type),
            "amount": _money(tx.amount),
            "currency": tx.currency,
            "direction": fact.direction if fact else None,
            "user_id": str(user.id),
            "customer_name": user.full_name,
            "counterparty_name": fact.counterparty_name if fact else None,
            "counterparty_account": fact.counterparty_mask if fact else None,
            "account_type": "individual",
            "business_id": None,
            "business_name": None,
        }
        for tx, fact, user in rows[:CTR_MAX_ROWS]
    ]
    business_items = _ctr_business_items(db, start, end)
    truncated = len(rows) > CTR_MAX_ROWS or len(items) + len(business_items) > CTR_MAX_ROWS
    items = sorted(items + business_items, key=lambda i: i["date"])[:CTR_MAX_ROWS]
    AdminAuditService.record(
        db,
        actor=actor,
        action="aml.ctr_export",
        target_type="aml_report",
        target_id=f"ctr:{date_from.isoformat()}:{date_to.isoformat()}",
        after={"rows": len(items)},
        request=request,
    )
    return {
        "from": date_from.isoformat(),
        "to": date_to.isoformat(),
        "threshold": _money(CTR_THRESHOLD),
        "business_threshold": _money(CTR_BUSINESS_THRESHOLD),
        "items": items,
        "truncated": truncated,
    }


def _ctr_business_items(db: Session, start: datetime, end: datetime) -> list[dict]:
    """Money into business accounts at or above the corporate threshold."""
    rows = (
        db.query(BusinessLedgerEntry, Business, Transaction.reference, User.full_name)
        .join(BusinessAccount, BusinessAccount.id == BusinessLedgerEntry.business_account_id)
        .join(Business, Business.id == BusinessAccount.business_id)
        .outerjoin(Transaction, Transaction.id == BusinessLedgerEntry.payer_transaction_id)
        .outerjoin(User, User.id == BusinessLedgerEntry.payer_user_id)
        .filter(
            BusinessLedgerEntry.amount >= CTR_BUSINESS_THRESHOLD,
            BusinessLedgerEntry.created_at >= start,
            BusinessLedgerEntry.created_at < end,
        )
        .order_by(BusinessLedgerEntry.created_at)
        .limit(CTR_MAX_ROWS + 1)
        .all()
    )
    return [
        {
            "date": _iso(entry.created_at),
            "reference": reference,
            "type": entry.source,
            "amount": _money(entry.amount),
            "currency": "NGN",
            "direction": entry.direction,
            "user_id": str(b.owner_user_id),
            "customer_name": b.legal_name,
            "counterparty_name": payer_name,
            "counterparty_account": None,
            "account_type": "business",
            "business_id": str(b.id),
            "business_name": b.legal_name,
        }
        for entry, b, reference, payer_name in rows
    ]
