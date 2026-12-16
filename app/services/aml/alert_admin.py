"""What the admin console reads and changes on alerts (AML plan 4.3).

Alerts are for compliance only. Closing one keeps the row; nothing here is ever
shown to the customer.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.db.models.admin_user import AdminUser
from app.db.models.aml_alert import ALERT_OPEN_STATUSES, AmlAlert
from app.db.models.aml_case import AmlCase, AmlCaseLink
from app.db.models.aml_rule import AmlRule
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_permissions import has_permission
from app.services.aml.case_service import case_summary
from app.utils.masking import mask_phone

# ``escalated`` is set only by opening a case from the alert (Task 8).
SETTABLE_STATUSES = ("new", "in_review", "closed_false_positive", "closed_no_action")
# Rules that raise without a row in ``aml_rules``.
_OTHER_RULES = {"R13": "Screening match", "R20": "Business review due"}


class AlertError(Exception):
    def __init__(self, code: str, status: int, message: str, details: dict | None = None) -> None:
        super().__init__(code)
        self.code, self.status, self.message, self.details = code, status, message, details


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.replace(tzinfo=value.tzinfo or UTC).isoformat()


def rule_names(db: Session) -> dict[str, str]:
    return {**_OTHER_RULES, **dict(db.query(AmlRule.code, AmlRule.name).all())}


def is_overdue(alert: AmlAlert, now: datetime) -> bool:
    if alert.status not in ALERT_OPEN_STATUSES or alert.shadow or alert.due_at is None:
        return False
    return alert.due_at.replace(tzinfo=alert.due_at.tzinfo or UTC) < now


def alert_dict(
    alert: AmlAlert, *, names: dict[str, str], users: dict[UUID, str], now: datetime
) -> dict:
    user = None
    if alert.user_id is not None:
        user = {"id": str(alert.user_id), "full_name": users.get(alert.user_id)}
    return {
        "id": str(alert.id),
        "rule_code": alert.rule_code,
        "rule_name": names.get(alert.rule_code, alert.rule_code),
        "user": user,
        "severity": alert.severity,
        "status": alert.status,
        "shadow": bool(alert.shadow),
        "context": alert.context,
        "assigned_to": str(alert.assigned_to) if alert.assigned_to else None,
        "due_at": _iso(alert.due_at),
        "overdue": is_overdue(alert, now),
        "created_at": _iso(alert.created_at),
        "closed_at": _iso(alert.closed_at),
        "closed_by": str(alert.closed_by) if alert.closed_by else None,
        "closing_note": alert.closing_note,
    }


def user_names(db: Session, ids: list[UUID]) -> dict[UUID, str]:
    ids = [i for i in ids if i is not None]
    if not ids:
        return {}
    return dict(db.query(User.id, User.full_name).filter(User.id.in_(ids)).all())


def get_alert(db: Session, alert_id: UUID, *, lock: bool = False) -> AmlAlert:
    q = db.query(AmlAlert).filter(AmlAlert.id == alert_id)
    if lock:
        q = q.with_for_update().populate_existing()
    row = q.first()
    if row is None:
        raise AlertError("ALERT_NOT_FOUND", 404, "Alert not found")
    return row


def alert_detail(db: Session, alert: AmlAlert, *, now: datetime) -> dict:
    """One screen for the reviewer (Baseline 5.5(a)(vi)): the alert, who it is
    about, their wallet, latest transactions and other alerts. The phone is
    masked; there is no BVN, NIN, email or account number here."""
    names = rule_names(db)
    out = alert_dict(alert, names=names, users=user_names(db, [alert.user_id]), now=now)
    linked = (
        db.query(AmlCaseLink.case_id)
        .filter(AmlCaseLink.link_type == "alert", AmlCaseLink.target_id == str(alert.id))
        .first()
    )
    out["case_id"] = str(linked[0]) if linked else None
    out["customer"] = None
    out["cases"] = []
    out["recent_transactions"] = []
    out["other_alerts"] = []
    if alert.user_id is None:
        return out
    user = db.get(User, alert.user_id)
    if user is None:
        return out
    wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
    out["customer"] = {
        "id": str(user.id),
        "full_name": user.full_name,
        "phone_masked": mask_phone(user.phone),
        "kyc_level": user.kyc_level.numeric,
        "bvn_verified": user.bvn_bidx is not None,
        "access_state": user.access_state.value,
        "aml_risk_rating": user.aml_risk_rating or "low",
        "joined_at": _iso(user.created_at),
        "wallet_balance": str(Decimal(wallet.balance if wallet else 0).quantize(Decimal("0.01"))),
    }
    out["cases"] = [
        case_summary(c)
        for c in db.query(AmlCase)
        .filter(AmlCase.user_id == user.id)
        .order_by(AmlCase.created_at.desc())
        .limit(20)
    ]
    out["recent_transactions"] = [
        {
            "reference": t.reference,
            "type": t.type.value,
            "status": t.status.value,
            "amount": str(Decimal(t.amount).quantize(Decimal("0.01"))),
            "created_at": _iso(t.created_at),
        }
        for t in db.query(Transaction)
        .filter(Transaction.user_id == user.id)
        .order_by(Transaction.created_at.desc())
        .limit(20)
    ]
    out["other_alerts"] = [
        {
            "id": str(a.id),
            "rule_code": a.rule_code,
            "rule_name": names.get(a.rule_code, a.rule_code),
            "severity": a.severity,
            "status": a.status,
            "shadow": bool(a.shadow),
            "created_at": _iso(a.created_at),
        }
        for a in db.query(AmlAlert)
        .filter(AmlAlert.user_id == user.id, AmlAlert.id != alert.id)
        .order_by(AmlAlert.created_at.desc())
        .limit(20)
    ]
    return out


def update_alert(
    db: Session,
    *,
    actor: AdminUser,
    alert_id: UUID,
    changes: dict,
    request: Any = None,
    now: datetime | None = None,
) -> AmlAlert:
    """Change status, assignee or closing note. A closed or escalated alert is
    final. Flushes; the caller commits."""
    now = now or datetime.now(UTC)
    alert = get_alert(db, alert_id, lock=True)
    if alert.status not in ALERT_OPEN_STATUSES:
        raise AlertError("ALERT_CLOSED", 409, "This alert is already closed.")
    before = {"status": alert.status, "assigned_to": str(alert.assigned_to or "") or None}

    if "assigned_to" in changes:
        assignee_id = changes["assigned_to"]
        if assignee_id is not None:
            assignee = db.get(AdminUser, assignee_id)
            if (
                assignee is None
                or not assignee.is_active
                or not has_permission(assignee.role, "aml.work")
            ):
                raise AlertError("ASSIGNEE_INVALID", 422, "That person cannot work on alerts.")
        alert.assigned_to = assignee_id

    status = changes.get("status")
    note = (changes.get("closing_note") or "").strip()
    closing = status is not None and status.startswith("closed_")
    if closing:
        if len(note) < 3:
            raise AlertError(
                "REASON_REQUIRED", 422, "Say why in at least 3 characters to close an alert."
            )
        alert.closed_at = now
        alert.closed_by = actor.id
        alert.closing_note = note
    elif note:
        raise AlertError(
            "NOTE_ONLY_ON_CLOSE", 422, "A closing note is only saved when the alert is closed."
        )
    if status is not None:
        alert.status = status

    after = {"status": alert.status, "assigned_to": str(alert.assigned_to or "") or None}
    if after == before:
        raise AlertError("ALERT_UNCHANGED", 409, "Nothing to change.")
    AdminAuditService.record(
        db,
        actor=actor,
        action="aml.alert.update",
        target_type="aml_alert",
        target_id=str(alert.id),
        before=before,
        after=after,
        reason=note or None,
        request=request,
    )
    return alert
