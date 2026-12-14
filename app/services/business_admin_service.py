"""Compliance review of business customers (business plan 4.4 and 4.9, Task B5).

The staff side of the state machine in ``business_state``:

    submitted ─claim─► in_review ─┬─ request changes ─► changes_requested
                                  ├─ reject ─► rejected (30 day wait, Task B3)
                                  └─ approve ─► (Celery) send to Anchor ─► kyb_submitted

Rules kept here:

* Every write takes the business row lock for a short local decision only,
  writes a ``business_verification_events`` row and the chained admin audit
  row in the same transaction, then commits. **No lock is held across a call
  to Anchor**: approve records the decision, commits, and queues
  ``send_business_to_anchor`` (``BusinessKybService.send_to_anchor`` claims
  the send itself and moves ``in_review`` to ``kyb_submitted``).
* Approve is refused while any officer has an open screening match or a
  failed identity check. A business with a PEP officer needs
  ``business.approve_pep`` (super admin), or a second person: compliance asks
  through the approvals inbox (``business.approve_pep`` action) and another
  admin with ``business.approve_pep.approve`` approves.
* Officer identity numbers are shown as ``****`` plus the last four only,
  everywhere, to every role. Support (``business.view`` without
  ``business.review``) sees no screening, PEP, identity check, risk reasons
  or internal notes, and cannot download documents.
* Every document download writes an audit row before any byte leaves.
* What the customer is told comes only from ``business_review_reasons``
  (neutral words, Review Focus "tipping off").
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.core.logger import log
from app.core.sealed_bytes import open_bytes
from app.db.models._enums import (
    BusinessActorType,
    BusinessRiskRating,
    OfficerIdentityCheck,
    OfficerScreening,
)
from app.db.models._enums import BusinessStatus as S
from app.db.models.admin_user import AdminUser
from app.db.models.business import Business
from app.db.models.business_account import BusinessAccount
from app.db.models.business_document import BusinessDocument, document_seal_owner
from app.db.models.business_officer import BusinessOfficer, mask_last4
from app.db.models.business_verification_event import BusinessVerificationEvent
from app.db.models.user import User
from app.services import business_freeze_service as freeze
from app.services import business_risk_service as risk
from app.services import business_screening as screening
from app.services import business_settings
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_permissions import has_permission
from app.services.business_kyb import APPROVED_REASON, SEND_CLAIM_TTL
from app.services.business_review_reasons import (
    CHANGE_REASONS,
    REJECT_REASONS,
    customer_reasons,
)
from app.services.business_state import transition

SCREENING_REASON = "screening_decision"
CLAIMED_REASON = "claimed"
CHANGES_REASON = "changes_requested"
# Event reason codes support must not see (screening is need to know), and
# internal reject codes, shown to support as plain "rejected".
_SCREENING_EVENT_CODES = frozenset({SCREENING_REASON})
_SUPPORT_REJECT_CODE = "rejected"

PEP_APPROVAL_ACTION = "business.approve_pep"
SCREENING_DECISIONS = ("false_positive", "pep", "sanctions")

_OPEN_SCREENING = frozenset(
    {OfficerScreening.possible_match.value, OfficerScreening.confirmed_match.value}
)
_FAILED_IDENTITY = frozenset(
    {OfficerIdentityCheck.mismatch.value, OfficerIdentityCheck.failed.value}
)
# Review clock (AML plan N7): high 1 business day, medium 3, low 7.
SLA_BUSINESS_DAYS = {
    BusinessRiskRating.high.value: 1,
    BusinessRiskRating.medium.value: 3,
    BusinessRiskRating.low.value: 7,
}
_ON_THE_CLOCK = frozenset({S.submitted.value, S.in_review.value})
# The review clock starts at a submission, or again when Anchor refuses and
# the business comes back to compliance.
_CLOCK_EVENT = or_(
    BusinessVerificationEvent.to_status == S.submitted.value,
    and_(
        BusinessVerificationEvent.to_status == S.in_review.value,
        BusinessVerificationEvent.from_status == S.kyb_rejected.value,
    ),
)
_OVERDUE_SCAN_CAP = 1000
# Verified businesses have a periodic review (B13).
_REVIEWED = (S.verified.value, S.active.value, S.under_review.value, S.suspended.value)
_EXTENSIONS = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}


@dataclass
class BusinessAdminError(Exception):
    code: str
    status: int
    message: str
    details: dict[str, Any] | None = field(default=None)

    def __post_init__(self) -> None:
        super().__init__(self.code)


def _err(code: str, status: int, message: str, **details: Any) -> BusinessAdminError:
    return BusinessAdminError(code, status, message, details or None)


def _not_found() -> BusinessAdminError:
    return _err("BUSINESS_NOT_FOUND", 404, "Business not found.")


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    v = _aware(value)
    return v.isoformat() if v else None


def add_business_days(start: datetime, days: int) -> datetime:
    """``start`` plus ``days`` weekdays (Saturday and Sunday skipped)."""
    current, added = start, 0
    while added < days:
        current += timedelta(days=1)
        if current.weekday() < 5:
            added += 1
    return current


def review_due_at(status: str, risk: str, submitted_at: datetime | None) -> datetime | None:
    if status not in _ON_THE_CLOCK or submitted_at is None:
        return None
    return add_business_days(_aware(submitted_at), SLA_BUSINESS_DAYS.get(risk, 3))  # type: ignore[arg-type]


def _periodic_due(b: Business, now: datetime) -> bool:
    due = _aware(b.next_review_at)
    return b.status in _REVIEWED and due is not None and due <= now


def enqueue_kyb_send(business_id: uuid.UUID, admin_id: uuid.UUID | None) -> bool:
    """Queue the send to Anchor (after the approval committed). A failed
    enqueue is logged; the business stays ``in_review`` with the approval
    recorded and approving again queues it again."""
    try:
        from app.workers.tasks.business_tasks import send_business_to_anchor  # noqa: PLC0415

        send_business_to_anchor.delay(str(business_id), str(admin_id) if admin_id else None)
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "business review: kyb send enqueue failed id=%s err=%s",
            business_id,
            type(exc).__name__,
        )
        return False


@dataclass(frozen=True)
class ApproveOutcome:
    outcome: str  # kyb_send_queued | approval_requested
    business: Business
    kyb_send_queued: bool = False
    approval: Any = None


class BusinessAdminService:
    def __init__(self, db: Session) -> None:
        self._db = db

    # ── rows ──────────────────────────────────────────────────────────────

    def _get(self, business_id: uuid.UUID) -> Business:
        b = self._db.get(Business, business_id)
        if b is None:
            raise _not_found()
        return b

    def _lock(self, business_id: uuid.UUID) -> Business:
        """Row lock for one short local decision; committed before any
        network call."""
        b = self._db.execute(
            select(Business)
            .where(Business.id == business_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if b is None:
            raise _not_found()
        return b

    def _officers(self, b: Business) -> list[BusinessOfficer]:
        return list(
            self._db.execute(
                select(BusinessOfficer)
                .where(BusinessOfficer.business_id == b.id)
                .where(BusinessOfficer.removed_at.is_(None))
                .order_by(BusinessOfficer.created_at)
            ).scalars()
        )

    def _review_events(
        self, ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, dict[str, BusinessVerificationEvent]]:
        """Per business: the last move to ``submitted`` and to ``in_review``."""
        out: dict[uuid.UUID, dict[str, BusinessVerificationEvent]] = {}
        if not ids:
            return out
        rows = self._db.execute(
            select(BusinessVerificationEvent)
            .where(BusinessVerificationEvent.business_id.in_(ids))
            .where(BusinessVerificationEvent.to_status.in_((S.submitted.value, S.in_review.value)))
            .where(BusinessVerificationEvent.from_status != BusinessVerificationEvent.to_status)
            .order_by(BusinessVerificationEvent.created_at)
        ).scalars()
        for e in rows:
            out.setdefault(e.business_id, {})[e.to_status] = e
        return out

    def _admins(self, ids: set[uuid.UUID]) -> dict[uuid.UUID, dict[str, str]]:
        ids = {i for i in ids if i}
        if not ids:
            return {}
        return {
            a.id: {"admin_id": str(a.id), "email": a.email}
            for a in self._db.execute(select(AdminUser).where(AdminUser.id.in_(ids))).scalars()
        }

    @staticmethod
    def _sending(b: Business) -> bool:
        started = _aware(b.kyb_send_started_at)
        return started is not None and datetime.now(UTC) - started < SEND_CLAIM_TTL

    # ── queue ─────────────────────────────────────────────────────────────

    def list_queue(
        self,
        viewer: AdminUser,
        *,
        status: str | None = None,
        risk: str | None = None,
        overdue: bool | None = None,
        limit: int = 20,
        offset: int = 0,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        if status is not None and status not in {s.value for s in S}:
            raise _err("INVALID_FILTER", 400, "Unknown status.", field="status")
        if risk is not None and risk not in {r.value for r in BusinessRiskRating}:
            raise _err("INVALID_FILTER", 400, "Unknown risk rating.", field="risk")
        now = now or datetime.now(UTC)
        clock = (
            select(
                BusinessVerificationEvent.business_id.label("business_id"),
                func.max(BusinessVerificationEvent.created_at).label("started_at"),
            )
            .where(_CLOCK_EVENT)
            .group_by(BusinessVerificationEvent.business_id)
            .subquery()
        )
        stmt = select(Business, clock.c.started_at).outerjoin(
            clock, clock.c.business_id == Business.id
        )
        if status is not None:
            stmt = stmt.where(Business.status == status)
        else:
            stmt = stmt.where(Business.status != S.draft.value)  # not ready for review
        if risk is not None:
            stmt = stmt.where(Business.risk_rating == risk)
        stmt = stmt.order_by(clock.c.started_at.asc().nulls_last(), Business.created_at)
        if overdue:
            # The clock skips weekends, so it is filtered here, not in SQL.
            stmt = stmt.where(
                or_(
                    Business.status.in_(_ON_THE_CLOCK),
                    and_(Business.status.in_(_REVIEWED), Business.next_review_at <= now),
                )
            ).limit(_OVERDUE_SCAN_CAP)
            rows = [
                (b, at)
                for b, at in self._db.execute(stmt).all()
                if _periodic_due(b, now)
                or ((due := review_due_at(b.status, b.risk_rating, at)) is not None and now > due)
            ]
            total, page = len(rows), rows[offset : offset + limit]
        else:
            total = self._db.execute(
                select(func.count()).select_from(stmt.order_by(None).subquery())
            ).scalar_one()
            page = [(b, at) for b, at in self._db.execute(stmt.limit(limit).offset(offset)).all()]
        can_review = has_permission(viewer.role, "business.review")
        businesses = [b for b, _ in page]
        events = self._review_events([b.id for b in businesses])
        claims = {b.id: events.get(b.id, {}).get(S.in_review.value) for b in businesses}
        admins = self._admins({e.actor_admin_id for e in claims.values() if e is not None})
        pep: set[uuid.UUID] = set()
        if can_review and businesses:
            pep = set(
                self._db.execute(
                    select(BusinessOfficer.business_id)
                    .where(BusinessOfficer.business_id.in_([b.id for b in businesses]))
                    .where(BusinessOfficer.removed_at.is_(None))
                    .where(BusinessOfficer.is_pep.is_(True))
                ).scalars()
            )
        items = []
        for b, started_at in page:
            due = review_due_at(b.status, b.risk_rating, started_at)
            claim = claims.get(b.id)
            submitted_event = events.get(b.id, {}).get(S.submitted.value)
            item: dict[str, Any] = {
                "id": str(b.id),
                "legal_name": b.legal_name,
                "registration_type": b.registration_type,
                "registration_number": b.registration_number,
                "status": b.status,
                "risk_rating": b.risk_rating,
                "owner_user_id": str(b.owner_user_id),
                "submitted_at": _iso(submitted_event.created_at) if submitted_event else None,
                "review_started_at": _iso(started_at),
                "review_due_at": _iso(due),
                "overdue": bool(due is not None and now > due) or _periodic_due(b, now),
                "periodic_review_due": _periodic_due(b, now),
                "next_review_at": _iso(b.next_review_at),
                "claimed_by": (
                    admins.get(claim.actor_admin_id)
                    if claim is not None and b.status == S.in_review.value
                    else None
                ),
            }
            if can_review:
                item["has_pep_officer"] = b.id in pep
            items.append(item)
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    # ── detail ────────────────────────────────────────────────────────────

    @staticmethod
    def officer_view(o: BusinessOfficer, b: Business, *, can_review: bool) -> dict[str, Any]:
        """Masks only, for every role (Review Focus 4)."""
        view: dict[str, Any] = {
            "id": str(o.id),
            "user_id": str(o.user_id) if o.user_id else None,
            "is_business_owner_user": o.user_id is not None and o.user_id == b.owner_user_id,
            "is_director": o.is_director,
            "is_owner": o.is_owner,
            "first_name": o.first_name,
            "middle_name": o.middle_name,
            "last_name": o.last_name,
            "maiden_name": o.maiden_name,
            "date_of_birth": o.date_of_birth.isoformat() if o.date_of_birth else None,
            "nationality": o.nationality,
            "title": o.title,
            "email": o.email,
            "phone": o.phone,
            "address": o.address,
            "percentage_owned": str(o.percentage_owned) if o.percentage_owned is not None else None,
            "bvn": mask_last4(o.bvn_last4),
            "id_type": o.id_type,
            "id_number": mask_last4(o.id_number_last4),
            "nin": mask_last4(o.nin_last4),
            "anchor_officer_ids": {
                "director": o.anchor_officer_id,
                "owner": o.anchor_owner_officer_id,
            },
        }
        if can_review:
            view["identity_check"] = o.identity_check
            view["screening"] = o.screening
            view["is_pep"] = bool(o.is_pep)
        return view

    @staticmethod
    def document_view(d: BusinessDocument) -> dict[str, Any]:
        return {
            "id": str(d.id),
            "officer_id": str(d.officer_id) if d.officer_id else None,
            "doc_type": d.doc_type,
            "status": d.status,
            # RC or BN number as typed; the TIN row already holds only a mask.
            "text_value": d.text_value,
            "has_file": d.file_ciphertext is not None,
            "mime": d.mime,
            "size_bytes": d.size_bytes,
            "sha256": d.sha256,
            "anchor_document_id": d.anchor_document_id,
            "superseded": d.superseded_at is not None,
            "uploaded_at": _iso(d.updated_at),
        }

    def detail(
        self,
        viewer: AdminUser,
        business_id: uuid.UUID,
        *,
        audit: bool = False,
        request: Any = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """The whole profile for the review screen. ``audit`` records the
        view (GET only; write routes return this without a second row)."""
        b = self._get(business_id)
        now = now or datetime.now(UTC)
        can_review = has_permission(viewer.role, "business.review")
        officers = self._officers(b)
        documents = list(
            self._db.execute(
                select(BusinessDocument)
                .where(BusinessDocument.business_id == b.id)
                .order_by(BusinessDocument.created_at)
            ).scalars()
        )
        events = list(
            self._db.execute(
                select(BusinessVerificationEvent)
                .where(BusinessVerificationEvent.business_id == b.id)
                .order_by(BusinessVerificationEvent.created_at.desc())
                .limit(200)
            ).scalars()
        )
        review = self._review_events([b.id]).get(b.id, {})
        submitted, claim = review.get(S.submitted.value), review.get(S.in_review.value)
        approval = next(
            (
                e
                for e in events
                if e.reason_code == APPROVED_REASON
                and (claim is None or e.created_at >= claim.created_at)
            ),
            None,
        )
        admins = self._admins({e.actor_admin_id for e in events if e.actor_admin_id is not None})
        clock_start = self._db.execute(
            select(func.max(BusinessVerificationEvent.created_at))
            .where(BusinessVerificationEvent.business_id == b.id)
            .where(_CLOCK_EVENT)
        ).scalar_one_or_none()
        due = review_due_at(b.status, b.risk_rating, clock_start)
        account = self._db.execute(
            select(BusinessAccount).where(BusinessAccount.business_id == b.id)
        ).scalar_one_or_none()
        if not can_review:
            events = [e for e in events if e.reason_code not in _SCREENING_EVENT_CODES]
        body: dict[str, Any] = {
            "id": str(b.id),
            "status": b.status,
            "owner_user_id": str(b.owner_user_id),
            "legal_name": b.legal_name,
            "trading_name": b.trading_name,
            "registration_type": b.registration_type,
            "registration_number": b.registration_number,
            "date_of_registration": b.date_of_registration.isoformat(),
            "industry": b.industry,
            "description": b.description,
            "website": b.website,
            "email_general": b.email_general,
            "email_support": b.email_support,
            "email_dispute": b.email_dispute,
            "phone": b.phone,
            "registered_address": b.registered_address,
            "operating_address": b.operating_address,
            "has_tin": b.tin_ciphertext is not None,
            "expected_monthly_volume": b.expected_monthly_volume,
            "risk_rating": b.risk_rating,
            "verified_at": _iso(b.verified_at),
            "next_review_at": _iso(b.next_review_at),
            "created_at": _iso(b.created_at),
            "updated_at": _iso(b.updated_at),
            "review": {
                "submitted_at": _iso(submitted.created_at) if submitted else None,
                "review_started_at": _iso(clock_start),
                "review_due_at": _iso(due),
                "overdue": bool(due is not None and now > due) or _periodic_due(b, now),
                "periodic_review_due": _periodic_due(b, now),
                "claimed_by": (
                    admins.get(claim.actor_admin_id)
                    if claim is not None and claim.actor_admin_id and b.status == S.in_review.value
                    else None
                ),
                "approved": (
                    {
                        "at": _iso(approval.created_at),
                        "by": admins.get(approval.actor_admin_id)
                        if approval.actor_admin_id
                        else None,
                    }
                    if approval is not None and b.status == S.in_review.value
                    else None
                ),
                # Exactly what the customer sees on GET /businesses/me.
                "customer_reasons": customer_reasons(b.status, b.review_reason_codes),
            },
            "anchor": {
                "customer_id": b.anchor_customer_id,
                "kyb_status": b.kyb_last_status,
                "kyb_checked_at": _iso(b.kyb_checked_at),
                "send_in_progress": self._sending(b),
                "send_started_at": _iso(b.kyb_send_started_at),
                # An earlier create was never answered: check Anchor first.
                "create_unknown": b.anchor_create_attempted_at is not None
                and b.anchor_customer_id is None,
            },
            "officers": [self.officer_view(o, b, can_review=can_review) for o in officers],
            "documents": [self.document_view(d) for d in documents],
            "events": [
                {
                    "id": str(e.id),
                    "from_status": e.from_status,
                    "to_status": e.to_status,
                    "actor_type": e.actor_type,
                    "actor_admin": admins.get(e.actor_admin_id) if e.actor_admin_id else None,
                    "actor_user_id": str(e.actor_user_id) if e.actor_user_id else None,
                    "reason_code": (
                        e.reason_code
                        if can_review or e.reason_code not in REJECT_REASONS
                        else _SUPPORT_REJECT_CODE
                    ),
                    **({"note": e.note} if can_review else {}),
                    "created_at": _iso(e.created_at),
                }
                for e in events
            ],
            "account": (
                {
                    "account_number": account.account_number_masked,
                    "balance": str(account.balance),
                    "status": account.status,
                    "compliance_frozen_at": _iso(account.compliance_frozen_at),
                }
                if account is not None
                else None
            ),
            "permissions": {
                "can_review": can_review,
                "can_approve": has_permission(viewer.role, "business.approve"),
                "can_suspend": has_permission(viewer.role, "business.suspend"),
                "can_approve_pep": has_permission(viewer.role, "business.approve_pep"),
                "can_request_pep_approval": has_permission(
                    viewer.role, "business.approve_pep.request"
                ),
            },
        }
        if can_review:
            body["risk_reasons"] = b.risk_reasons
            body["risk_history"] = risk.history(self._db, b.id)
            body["name_screening"] = screening.business_name_status(self._db, b.id)
            body["compliance_hold"] = (
                {
                    "since": _iso(b.compliance_suspended_at),
                    "reason_code": b.compliance_suspend_reason,
                }
                if b.compliance_suspended_at is not None
                else None
            )
            body["has_pep_officer"] = any(o.is_pep for o in officers)
        if audit:
            AdminAuditService.record(
                self._db,
                actor=viewer,
                action="business.view",
                target_type="business",
                target_id=str(b.id),
                request=request,
            )
            self._db.commit()
        return body

    # ── documents ─────────────────────────────────────────────────────────

    def download_document(
        self,
        admin: AdminUser,
        business_id: uuid.UUID,
        document_id: uuid.UUID,
        *,
        request: Any = None,
    ) -> tuple[bytes, str, str]:
        """(bytes, mime, file name). The audit row commits before the bytes
        are returned; if it cannot be written, nothing is returned."""
        doc = self._db.get(BusinessDocument, document_id)
        if doc is None or doc.business_id != business_id:
            raise _err("DOCUMENT_NOT_FOUND", 404, "Document not found.")
        if doc.file_ciphertext is None:
            raise _err("DOCUMENT_HAS_NO_FILE", 409, "This document has no file.")
        data = open_bytes(doc.file_ciphertext, owner=document_seal_owner(doc.id))
        AdminAuditService.record(
            self._db,
            actor=admin,
            action="business.document_download",
            target_type="business_document",
            target_id=str(doc.id),
            after={
                "business_id": str(business_id),
                "doc_type": doc.doc_type,
                "size_bytes": doc.size_bytes,
                "sha256": doc.sha256,
            },
            request=request,
        )
        self._db.commit()
        mime = doc.mime or "application/octet-stream"
        name = f"{doc.doc_type.lower()}_{str(doc.id)[:8]}.{_EXTENSIONS.get(mime, 'bin')}"
        return data, mime, name

    # ── review actions ────────────────────────────────────────────────────

    def _event(self, b: Business, admin: AdminUser, reason_code: str, note: str | None) -> None:
        """An admin decision that does not move the state (an approval, a
        screening decision): kept on the timeline as from = to."""
        self._db.add(
            BusinessVerificationEvent(
                business_id=b.id,
                from_status=b.status,
                to_status=b.status,
                actor_type=BusinessActorType.admin.value,
                actor_admin_id=admin.id,
                reason_code=reason_code,
                note=note,
            )
        )

    def _audit(
        self,
        admin: AdminUser,
        action: str,
        b: Business,
        *,
        before: dict[str, Any],
        after: dict[str, Any],
        reason: str | None,
        request: Any,
        approval_id: uuid.UUID | None = None,
    ) -> None:
        AdminAuditService.record(
            self._db,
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

    def _require_in_review(self, b: Business) -> None:
        if b.status != S.in_review.value:
            raise _err(
                "BUSINESS_NOT_IN_REVIEW",
                409,
                "Claim this business for review first.",
                current_status=b.status,
            )
        if self._sending(b):
            raise _err(
                "BUSINESS_SEND_IN_PROGRESS",
                409,
                "This business is being sent to our partner. Try again shortly.",
            )

    def claim(
        self, admin: AdminUser, business_id: uuid.UUID, *, note: str | None, request: Any = None
    ) -> Business:
        b = self._lock(business_id)
        if b.status != S.submitted.value:
            self._db.rollback()
            raise _err(
                "BUSINESS_NOT_SUBMITTED",
                409,
                "Only a submitted business can be claimed.",
                current_status=b.status,
            )
        transition(
            self._db,
            b,
            S.in_review,
            actor_type=BusinessActorType.admin,
            actor_admin_id=admin.id,
            reason_code=CLAIMED_REASON,
            note=note,
        )
        self._audit(
            admin,
            "business.claim",
            b,
            before={"status": S.submitted.value},
            after={"status": S.in_review.value},
            reason=note,
            request=request,
        )
        self._db.commit()
        return b

    def request_changes(
        self,
        admin: AdminUser,
        business_id: uuid.UUID,
        *,
        reasons: list[str],
        note: str,
        request: Any = None,
    ) -> Business:
        codes = list(dict.fromkeys(reasons))
        unknown = [c for c in codes if c not in CHANGE_REASONS]
        if not codes or unknown:
            raise _err(
                "REASON_UNKNOWN",
                422,
                "Pick one or more reasons from the list.",
                unknown=unknown,
                allowed=sorted(CHANGE_REASONS),
            )
        b = self._lock(business_id)
        try:
            self._require_in_review(b)
        except BusinessAdminError:
            self._db.rollback()
            raise
        transition(
            self._db,
            b,
            S.changes_requested,
            actor_type=BusinessActorType.admin,
            actor_admin_id=admin.id,
            reason_code=CHANGES_REASON,
            note=note,
        )
        b.review_reason_codes = codes
        self._audit(
            admin,
            "business.request_changes",
            b,
            before={"status": S.in_review.value},
            after={"status": S.changes_requested.value, "reasons": codes},
            reason=note,
            request=request,
        )
        self._db.commit()
        return b

    def reject(
        self,
        admin: AdminUser,
        business_id: uuid.UUID,
        *,
        reason_code: str,
        note: str,
        request: Any = None,
    ) -> Business:
        if reason_code not in REJECT_REASONS:
            raise _err(
                "REASON_UNKNOWN",
                422,
                "Pick a reason from the list.",
                allowed=sorted(REJECT_REASONS),
            )
        b = self._lock(business_id)
        try:
            self._require_in_review(b)
        except BusinessAdminError:
            self._db.rollback()
            raise
        transition(
            self._db,
            b,
            S.rejected,
            actor_type=BusinessActorType.admin,
            actor_admin_id=admin.id,
            reason_code=reason_code,
            note=note,
        )
        b.review_reason_codes = []
        self._audit(
            admin,
            "business.reject",
            b,
            before={"status": S.in_review.value},
            after={"status": S.rejected.value, "reason_code": reason_code},
            reason=note,
            request=request,
        )
        self._db.commit()
        return b

    def check_approvable(self, b: Business) -> list[BusinessOfficer]:
        """Why this business cannot be approved now, else its officers."""
        self._require_in_review(b)
        owner = self._db.get(User, b.owner_user_id)
        if freeze.owner_blocks(owner) or b.compliance_suspended_at is not None:
            raise _err(
                "BUSINESS_OWNER_NOT_ACTIVE",
                409,
                "The owner or the business is suspended. Lift that before approving.",
            )
        if b.anchor_create_attempted_at is not None and b.anchor_customer_id is None:
            raise _err(
                "BUSINESS_ANCHOR_CREATE_UNKNOWN",
                409,
                "An earlier send to our partner was never answered. Check it with them first.",
            )
        officers = self._officers(b)
        name_status = screening.business_name_status(self._db, b.id)
        open_matches = [str(o.id) for o in officers if o.screening in _OPEN_SCREENING]
        if name_status in _OPEN_SCREENING:
            open_matches.append("name")
        if open_matches:
            raise _err(
                "BUSINESS_SCREENING_OPEN",
                409,
                "Decide every screening match before approving.",
                officer_ids=open_matches,
            )
        unscreened = [str(o.id) for o in officers if o.screening == OfficerScreening.not_run.value]
        if name_status == OfficerScreening.not_run.value:
            unscreened.append("name")
        if unscreened:
            raise _err(
                "BUSINESS_SCREENING_PENDING",
                409,
                "Some screening has not run. Screen again, then approve.",
                officer_ids=unscreened,
            )
        failed = [str(o.id) for o in officers if o.identity_check in _FAILED_IDENTITY]
        if failed:
            raise _err(
                "BUSINESS_IDENTITY_NOT_MATCHED",
                409,
                "An officer's identity check failed. Request changes or reject.",
                officer_ids=failed,
            )
        return officers

    def record_approval(
        self,
        admin: AdminUser,
        b: Business,
        *,
        note: str,
        pep: bool,
        request: Any = None,
        approval_id: uuid.UUID | None = None,
    ) -> None:
        """Write the decision (event and audit) in the caller's transaction.
        The state stays ``in_review`` until the send moves it."""
        self._event(b, admin, APPROVED_REASON, note)
        self._audit(
            admin,
            "business.approve",
            b,
            before={"status": S.in_review.value},
            after={"status": S.in_review.value, "kyb_send": "queued", "pep_officer": pep},
            reason=note,
            request=request,
            approval_id=approval_id,
        )

    def approve(
        self,
        admin: AdminUser,
        business_id: uuid.UUID,
        *,
        note: str,
        request: Any = None,
    ) -> ApproveOutcome:
        if not business_settings.business_enabled(self._db):
            raise _err("FEATURE_DISABLED", 409, "Business customers are switched off here.")
        b = self._lock(business_id)
        if b.status == S.in_review.value:
            # Kept whatever happens next: a match found now is evidence.
            screening.screen_missing(self._db, b, actor_id=admin.id)
            risk.apply_rules(self._db, b)
            self._db.commit()
            b = self._lock(business_id)
        try:
            officers = self.check_approvable(b)
        except BusinessAdminError:
            self._db.rollback()
            raise
        pep = any(o.is_pep for o in officers)
        if pep and not has_permission(admin.role, "business.approve_pep"):
            self._db.rollback()  # release the lock before the approvals inbox
            if not has_permission(admin.role, "business.approve_pep.request"):
                raise _err(
                    "ADMIN_FORBIDDEN",
                    403,
                    "Your role does not allow this action",
                    permission="business.approve_pep",
                )
            from app.services.admin_approval_service import AdminApprovalService  # noqa: PLC0415

            approval = AdminApprovalService.request(
                self._db,
                actor=admin,
                action_type=PEP_APPROVAL_ACTION,
                payload={"business_id": str(business_id), "note": note},
                reason=note,
                request=request,
            )
            return ApproveOutcome("approval_requested", self._get(business_id), approval=approval)
        self.record_approval(admin, b, note=note, pep=pep, request=request)
        self._db.commit()
        queued = enqueue_kyb_send(b.id, admin.id)
        return ApproveOutcome("kyb_send_queued", b, kyb_send_queued=queued)

    def screening_decision(
        self,
        admin: AdminUser,
        business_id: uuid.UUID,
        officer_id: uuid.UUID,
        *,
        decision: str,
        note: str,
        request: Any = None,
    ) -> BusinessOfficer:
        """Decide a possible screening match on one officer.

        ``false_positive``: not this person (cleared). ``pep``: a politically
        exposed person, which is not a refusal (cleared, marked PEP, so
        approval needs ``business.approve_pep``). ``sanctions``: a confirmed
        match: the business is rejected (or suspended once verified), an AML
        case is opened on the owner and the risk goes high."""
        if decision not in SCREENING_DECISIONS:
            raise _err(
                "DECISION_UNKNOWN", 422, "Unknown decision.", allowed=list(SCREENING_DECISIONS)
            )
        b = self._lock(business_id)
        o = self._db.get(BusinessOfficer, officer_id)
        if o is None or o.business_id != b.id or o.removed_at is not None:
            self._db.rollback()
            raise _err("OFFICER_NOT_FOUND", 404, "Officer not found.")
        if o.screening != OfficerScreening.possible_match.value:
            self._db.rollback()
            raise _err(
                "SCREENING_NOT_OPEN",
                409,
                "There is no open screening match for this officer.",
                screening=o.screening,
            )
        if decision == "sanctions" and self._sending(b):
            self._db.rollback()
            raise _err(
                "BUSINESS_SEND_IN_PROGRESS",
                409,
                "This business is being sent to our partner. Try again shortly.",
            )
        before = {"screening": o.screening, "is_pep": bool(o.is_pep)}
        rows = screening.resolve_rows(
            self._db,
            subject_type=screening.OFFICER_SUBJECT,
            subject_ids=screening.officer_subject_ids(self._db, o),
            resolution=(
                screening.FALSE_POSITIVE if decision == "false_positive" else screening.CONFIRMED
            ),
            admin_id=admin.id,
            note=note,
            pep=decision == "pep",
        )
        if decision == "sanctions":
            o.screening = OfficerScreening.confirmed_match.value
        else:
            o.screening = OfficerScreening.cleared_by_compliance.value
            if decision == "pep":
                o.is_pep = True
        self._event(b, admin, SCREENING_REASON, f"officer {o.id}: {decision}. {note}")
        AdminAuditService.record(
            self._db,
            actor=admin,
            action="business.screening_decision",
            target_type="business_officer",
            target_id=str(o.id),
            before=before,
            after={
                "business_id": str(b.id),
                "decision": decision,
                "screening": o.screening,
                "is_pep": bool(o.is_pep),
            },
            reason=note,
            request=request,
        )
        if decision == "sanctions":
            from app.services.business_compliance_service import (  # noqa: PLC0415
                confirmed_sanctions,
            )

            confirmed_sanctions(self._db, admin, b, rows, note=note, request=request)
        else:
            risk.apply_rules(self._db, b)
        self._db.commit()
        if decision == "sanctions":
            freeze.enqueue_business(business_id)
        return o
