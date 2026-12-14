"""Compliance actions on a business added by the AML work (business plan 4.4
and 4.7, Task B6): deciding screening matches and what a confirmed one does,
screening again, suspending, reactivating and the periodic review.

Every write takes the business row lock, writes the chained admin audit row
and the business timeline in one transaction, then commits. Anchor is never
called here: freezes are queued (``business_freeze_service``).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from app.db.models._enums import BusinessActorType, OfficerScreening
from app.db.models._enums import BusinessStatus as S
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminUser
from app.db.models.aml_alert import ALERT_OPEN_STATUSES, AmlAlert
from app.db.models.business import FINISHED_STATUSES, Business
from app.db.models.business_officer import BusinessOfficer
from app.db.models.business_verification_event import BusinessVerificationEvent
from app.db.models.screening_result import ScreeningResult
from app.services import business_freeze_service as freeze
from app.services import business_risk_service as risk
from app.services import business_screening as screening
from app.services.admin_approval_service import AdminApprovalError, ExecContext
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_permissions import has_permission
from app.services.aml.case_service import CaseService
from app.services.business_kyb import SEND_CLAIM_TTL
from app.services.business_state import transition
from app.services.user_access_service import ACCESS_REASON_CODES, DIRECT_LIFT_REASONS

NAME_DECISIONS = ("false_positive", "sanctions")
SANCTIONS_REASON = "sanctions_match"
REJECT_CODE = "screening_match"  # business_review_reasons.REJECT_REASONS
SCREENING_REASON = "screening_decision"
SUSPEND_REASON = "suspended_by_compliance"
REACTIVATE_REASON = "reactivated_by_compliance"
REVIEW_REASON = "review_completed"
NOTE_MIN = 3
# Not verified yet: a confirmed sanctions match rejects these outright.
_PRE_VERIFICATION = frozenset(
    {
        S.draft.value,
        S.submitted.value,
        S.in_review.value,
        S.changes_requested.value,
        S.kyb_submitted.value,
        S.awaiting_documents.value,
        S.kyb_manual_review.value,
        S.kyb_rejected.value,
    }
)
_MATCHED = (OfficerScreening.possible_match.value, OfficerScreening.confirmed_match.value)


class ComplianceError(Exception):
    def __init__(self, code: str, status: int, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.code, self.status, self.message, self.details = code, status, message, details or {}


def _err(code: str, status: int, message: str, **details: Any) -> ComplianceError:
    return ComplianceError(code, status, message, details or None)


def _note(note: str | None) -> str:
    text = (note or "").strip()
    if len(text) < NOTE_MIN:
        raise _err("REASON_REQUIRED", 422, "Write a note.")
    return text[:1000]


def _lock(db: Session, business_id: uuid.UUID) -> Business:
    b = freeze.lock_business(db, business_id)
    if b is None:
        db.rollback()
        raise _err("BUSINESS_NOT_FOUND", 404, "Business not found.")
    return b


def _event(db: Session, b: Business, admin: AdminUser, code: str, note: str | None) -> None:
    db.add(
        BusinessVerificationEvent(
            business_id=b.id,
            from_status=b.status,
            to_status=b.status,
            actor_type=BusinessActorType.admin.value,
            actor_admin_id=admin.id,
            reason_code=code,
            note=note,
        )
    )


def _audit(
    db: Session,
    admin: AdminUser,
    action: str,
    b: Business,
    *,
    before: dict,
    after: dict,
    reason: str | None,
    request: Any,
    approval_id: uuid.UUID | None = None,
) -> None:
    AdminAuditService.record(
        db,
        actor=admin,
        action=action,
        target_type="business",
        target_id=str(b.id),
        before=before,
        after=after,
        reason=reason,
        approval_id=approval_id,
        request=request,
    )


def _sending(b: Business) -> bool:
    started = b.kyb_send_started_at
    return started is not None and datetime.now(UTC) - risk._aware(started) < SEND_CLAIM_TTL


def open_matches(db: Session, b: Business) -> list[str]:
    """Officer ids (and ``name``) with an undecided or confirmed match."""
    out = [
        str(o.id)
        for o in db.query(BusinessOfficer).filter(
            BusinessOfficer.business_id == b.id,
            BusinessOfficer.removed_at.is_(None),
            BusinessOfficer.screening.in_(_MATCHED),
        )
    ]
    if screening.business_name_status(db, b.id) in _MATCHED:
        out.append("name")
    return out


def confirmed_sanctions(
    db: Session,
    admin: AdminUser,
    b: Business,
    rows: list[ScreeningResult],
    *,
    note: str,
    request: Any = None,
) -> None:
    """A confirmed sanctions match (plan 4.3): high risk, an AML case on the
    owner with the R13 alerts, and the business rejected when not yet verified
    or suspended when it is. In the caller's transaction."""
    risk.raise_for_screening(db, b, actor=admin, note="Confirmed sanctions match")
    alert_ids = []
    for alert_id in dict.fromkeys(r.alert_id for r in rows if r.alert_id):
        alert = db.get(AmlAlert, alert_id)
        if alert is not None and alert.status in ALERT_OPEN_STATUSES:
            alert_ids.append(alert_id)
    CaseService.open(
        db,
        actor=admin,
        user_id=b.owner_user_id,
        source="alert" if alert_ids else "manual",
        alert_ids=alert_ids,
        note=f"Confirmed sanctions match on business {b.id}. {note}",
        priority="high",
        request=request,
    )
    if b.status in _PRE_VERIFICATION:
        before = b.status
        transition(
            db,
            b,
            S.rejected,
            actor_type=BusinessActorType.admin,
            actor_admin_id=admin.id,
            reason_code=REJECT_CODE,
            note=note,
        )
        b.review_reason_codes = []
        _audit(
            db,
            admin,
            "business.reject",
            b,
            before={"status": before},
            after={"status": S.rejected.value, "reason_code": REJECT_CODE},
            reason=note,
            request=request,
        )
        return
    if b.status not in FINISHED_STATUSES:
        _hold(db, admin, b, SANCTIONS_REASON, note, request)


def _hold(
    db: Session,
    admin: AdminUser,
    b: Business,
    reason_code: str,
    note: str,
    request: Any,
) -> None:
    before = b.status
    b.compliance_suspended_at = datetime.now(UTC)
    b.compliance_suspend_reason = reason_code
    freeze.apply_state(db, b)
    _event(db, b, admin, SUSPEND_REASON, f"{reason_code}. {note}")
    _audit(
        db,
        admin,
        "business.suspend",
        b,
        before={"status": before},
        after={"status": b.status, "reason_code": reason_code},
        reason=note,
        request=request,
    )


class BusinessComplianceService:
    def __init__(self, db: Session) -> None:
        self._db = db

    def name_screening_decision(
        self,
        admin: AdminUser,
        business_id: uuid.UUID,
        *,
        decision: str,
        note: str,
        request: Any = None,
    ) -> None:
        if decision not in NAME_DECISIONS:
            raise _err("DECISION_UNKNOWN", 422, "Unknown decision.", allowed=list(NAME_DECISIONS))
        note = _note(note)
        b = _lock(self._db, business_id)
        if decision == "sanctions" and _sending(b):
            self._db.rollback()
            raise _err(
                "BUSINESS_SEND_IN_PROGRESS",
                409,
                "This business is being sent to our partner. Try again shortly.",
            )
        rows = screening.resolve_rows(
            self._db,
            subject_type=screening.BUSINESS_SUBJECT,
            subject_ids=[str(b.id)],
            resolution=(
                screening.FALSE_POSITIVE if decision == "false_positive" else screening.CONFIRMED
            ),
            admin_id=admin.id,
            note=note,
        )
        if not rows:
            self._db.rollback()
            raise _err("SCREENING_NOT_OPEN", 409, "There is no open match on the business name.")
        _event(self._db, b, admin, SCREENING_REASON, f"name: {decision}. {note}")
        _audit(
            self._db,
            admin,
            "business.screening_decision",
            b,
            before={"name_screening": "possible_match"},
            after={"subject": "name", "decision": decision},
            reason=note,
            request=request,
        )
        if decision == "sanctions":
            confirmed_sanctions(self._db, admin, b, rows, note=note, request=request)
        else:
            risk.apply_rules(self._db, b)
        self._db.commit()
        if decision == "sanctions":
            freeze.enqueue_business(business_id)

    def rescreen(self, admin: AdminUser, business_id: uuid.UUID, *, request: Any = None) -> None:
        b = _lock(self._db, business_id)
        if b.status in FINISHED_STATUSES:
            self._db.rollback()
            raise _err("BUSINESS_FINISHED", 409, "This business profile is closed.")
        screening.screen_all(self._db, b, actor_id=admin.id)
        risk.apply_rules(self._db, b)
        _audit(
            self._db,
            admin,
            "business.rescreen",
            b,
            before={},
            after={"open_matches": len(open_matches(self._db, b))},
            reason=None,
            request=request,
        )
        self._db.commit()

    def suspend(
        self,
        admin: AdminUser,
        business_id: uuid.UUID,
        *,
        reason_code: str,
        note: str,
        request: Any = None,
    ) -> None:
        if reason_code not in ACCESS_REASON_CODES:
            raise _err(
                "REASON_UNKNOWN",
                422,
                "Pick a reason from the list.",
                allowed=list(ACCESS_REASON_CODES),
            )
        note = _note(note)
        b = _lock(self._db, business_id)
        if b.compliance_suspended_at is not None:
            self._db.rollback()
            raise _err("BUSINESS_ALREADY_SUSPENDED", 409, "This business is already suspended.")
        if b.status not in freeze.SUSPENDABLE and b.status != S.suspended.value:
            self._db.rollback()
            raise _err(
                "BUSINESS_NOT_SUSPENDABLE",
                409,
                "Only a verified business can be suspended. Reject it instead.",
                current_status=b.status,
            )
        _hold(self._db, admin, b, reason_code, note, request)
        self._db.commit()
        freeze.enqueue_business(business_id)

    def _check_liftable(self, b: Business | None) -> Business:
        if b is None:
            raise _err("BUSINESS_NOT_FOUND", 404, "Business not found.")
        if b.compliance_suspended_at is None:
            raise _err("BUSINESS_NOT_SUSPENDED", 409, "Compliance is not holding this business.")
        confirmed = self._db.query(BusinessOfficer.id).filter(
            BusinessOfficer.business_id == b.id,
            BusinessOfficer.removed_at.is_(None),
            BusinessOfficer.screening == OfficerScreening.confirmed_match.value,
        )
        if confirmed.first() is not None or (
            screening.business_name_status(self._db, b.id) == OfficerScreening.confirmed_match.value
        ):
            raise _err(
                "BUSINESS_SANCTIONS_CONFIRMED",
                409,
                "A confirmed sanctions match keeps this business suspended.",
            )
        return b

    def lift(
        self,
        admin: AdminUser,
        b: Business,
        *,
        note: str,
        request: Any = None,
        approval_id: uuid.UUID | None = None,
    ) -> None:
        """Remove the compliance hold (the owner's state may still suspend it).
        In the caller's transaction."""
        before = {"status": b.status, "reason_code": b.compliance_suspend_reason}
        b.compliance_suspended_at = None
        b.compliance_suspend_reason = None
        freeze.apply_state(self._db, b)
        _event(self._db, b, admin, REACTIVATE_REASON, note)
        _audit(
            self._db,
            admin,
            "business.reactivate",
            b,
            before=before,
            after={"status": b.status},
            reason=note,
            request=request,
            approval_id=approval_id,
        )

    def reactivate(
        self, admin: AdminUser, business_id: uuid.UUID, *, note: str, request: Any = None
    ) -> AdminApproval | None:
        """Lifts directly only for a reason users are lifted for directly;
        anything else waits for a second admin (AML plan N8)."""
        note = _note(note)
        b = _lock(self._db, business_id)
        try:
            self._check_liftable(b)
        except ComplianceError:
            self._db.rollback()
            raise
        if b.compliance_suspend_reason not in DIRECT_LIFT_REASONS:
            self._db.rollback()  # the approvals inbox takes its own locks
            from app.services.admin_approval_service import (  # noqa: PLC0415
                AdminApprovalService,
            )

            return AdminApprovalService.request(
                self._db,
                actor=admin,
                action_type="business.reactivate",
                payload={"business_id": str(business_id)},
                reason=note,
                request=request,
            )
        self.lift(admin, b, note=note, request=request)
        self._db.commit()
        freeze.enqueue_business(business_id)
        return None

    def complete_review(
        self, admin: AdminUser, business_id: uuid.UUID, *, note: str, request: Any = None
    ) -> None:
        """The periodic review (B13), or the review of a change made after
        verification (B18: ``under_review`` goes back to ``active``). Screens
        again first; an open match stops it."""
        note = _note(note)
        now = datetime.now(UTC)
        b = _lock(self._db, business_id)
        due = b.next_review_at is not None and risk._aware(b.next_review_at) <= now
        reviewable = b.status == S.under_review.value or (
            due and b.status in (S.verified.value, S.active.value, S.suspended.value)
        )
        if not reviewable:
            self._db.rollback()
            raise _err("BUSINESS_NO_REVIEW_DUE", 409, "No review is due for this business.")
        pep = (
            self._db.query(BusinessOfficer.id)
            .filter(
                BusinessOfficer.business_id == b.id,
                BusinessOfficer.removed_at.is_(None),
                BusinessOfficer.is_pep.is_(True),
            )
            .first()
        )
        if pep is not None and not has_permission(admin.role, "business.approve_pep"):
            self._db.rollback()
            raise _err(
                "ADMIN_FORBIDDEN",
                403,
                "Your role does not allow this action",
                permission="business.approve_pep",
            )
        screening.screen_all(self._db, b, actor_id=admin.id)
        risk.apply_rules(self._db, b)
        matches = open_matches(self._db, b)
        if matches:
            self._db.commit()  # keep the evidence and the alerts
            raise _err(
                "BUSINESS_SCREENING_OPEN",
                409,
                "Decide every screening match first.",
                subjects=matches,
            )
        before = b.status
        b.next_review_at = now + risk.review_interval(b.risk_rating)
        if b.status == S.under_review.value:
            transition(
                self._db,
                b,
                S.active,
                actor_type=BusinessActorType.admin,
                actor_admin_id=admin.id,
                reason_code=REVIEW_REASON,
                note=note,
            )
        else:
            _event(self._db, b, admin, REVIEW_REASON, note)
        _audit(
            self._db,
            admin,
            "business.complete_review",
            b,
            before={"status": before},
            after={"status": b.status, "next_review_at": b.next_review_at.isoformat()},
            reason=note,
            request=request,
        )
        self._db.commit()


# ── approval action ``business.reactivate`` ──────────────────────────────


def _payload_business(db: Session, payload: dict, *, lock: bool) -> Business:
    if set(payload) - {"compliance_suspended_at"} != {"business_id"}:
        raise AdminApprovalError(
            "APPROVAL_PAYLOAD_INVALID", 422, "Payload must have exactly: business_id."
        )
    try:
        bid = uuid.UUID(str(payload["business_id"]))
    except ValueError:
        raise AdminApprovalError(
            "APPROVAL_PAYLOAD_INVALID", 422, "business_id is not valid."
        ) from None
    b = freeze.lock_business(db, bid) if lock else db.get(Business, bid)
    if b is None:
        raise AdminApprovalError("BUSINESS_NOT_FOUND", 404, "Business not found.")
    try:
        return BusinessComplianceService(db)._check_liftable(b)
    except ComplianceError as exc:
        raise AdminApprovalError(exc.code, exc.status, exc.message) from None


def validate_reactivate(db: Session, payload: dict, actor: AdminUser) -> dict:
    b = _payload_business(db, payload, lock=False)
    # Bound to this suspension: a new one after the request makes it stale.
    return {
        "business_id": str(b.id),
        "compliance_suspended_at": risk._aware(b.compliance_suspended_at).isoformat(),
    }


def execute_reactivate(
    db: Session, approval: AdminApproval, approver: AdminUser, ctx: ExecContext
) -> None:
    b = _payload_business(db, approval.payload, lock=True)
    held = risk._aware(b.compliance_suspended_at).isoformat()
    if approval.payload.get("compliance_suspended_at") != held:
        raise AdminApprovalError(
            "APPROVAL_STALE", 409, "This business was suspended again since the request."
        )
    BusinessComplianceService(db).lift(
        approver,
        b,
        note=approval.reason or "approved",
        request=ctx.request,
        approval_id=approval.id,
    )
    if ctx.after_commit is not None:
        business_id = b.id
        ctx.after_commit.append(lambda: freeze.enqueue_business(business_id))
