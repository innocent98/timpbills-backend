"""Business risk rating (business plan 4.7, decisions B12 and B13; Task B6).

Every business starts ``medium``. The rules raise it to ``high`` for a PEP
director or owner, a foreign director or owner, a high risk industry, a
business registered less than six months ago or a screening match. Rules only
raise. Lowering a high rating needs a second admin (approval
``business.risk_lower``); the reasons that approval saw are accepted, so the
nightly run raises the business again only for a reason it did not see.

Every change, and every new reason on an already high business, writes
``business_risk_rating_events`` (append only). ``businesses.risk_reasons``
keeps the reason codes that apply now; the event rows keep them with the
officer or industry they point at.

The rating also sets how often the business is reviewed: every year when
high, every three years otherwise.

Internal only: never shown to the customer.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.db.models._enums import BusinessActorType, BusinessRiskRating, OfficerScreening
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminUser
from app.db.models.business import FINISHED_STATUSES, Business
from app.db.models.business_officer import BusinessOfficer
from app.db.models.business_risk_rating_event import BusinessRiskRatingEvent
from app.services import business_screening
from app.services.admin_approval_service import AdminApprovalError, ExecContext
from app.services.admin_audit_service import AdminAuditService

HIGH = BusinessRiskRating.high.value
RATINGS = tuple(r.value for r in BusinessRiskRating)
# Betting, money transfer, real estate and used cars (B12). The declared
# industry list has no crypto or jewellery value; compliance raises those by
# hand.
HIGH_RISK_INDUSTRIES = frozenset(
    {
        "gaming_betting",
        "gaming_lotteries",
        "gaming_prediction_services",
        "financial_services_remittances",
        "financial_services_mobile_wallets",
        "financial_services_payment_solution_service_providers",
        "commerce_real_estate",
        "real_estate",
        "commerce_automobiles",
    }
)
NEW_BUSINESS_AGE = timedelta(days=183)  # "less than 6 months"
REVIEW_EVERY_HIGH = timedelta(days=365)
REVIEW_EVERY = timedelta(days=3 * 365)
REASON_MIN = 10
REASON_MAX = 1000
_MATCHED = (OfficerScreening.possible_match.value, OfficerScreening.confirmed_match.value)


class BusinessRiskError(Exception):
    def __init__(self, code: str, status: int, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.code, self.status, self.message, self.details = code, status, message, details or {}


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def review_interval(rating: str) -> timedelta:
    return REVIEW_EVERY_HIGH if rating == HIGH else REVIEW_EVERY


def schedule_first_review(b: Business, *, now: datetime | None = None) -> None:
    """At verification; an earlier date already set (documents to look at) wins."""
    if b.next_review_at is None:
        b.next_review_at = (now or datetime.now(UTC)) + review_interval(b.risk_rating)


def _shorten_review(b: Business, now: datetime) -> None:
    if b.next_review_at is None or b.risk_rating != HIGH:
        return
    latest = now + REVIEW_EVERY_HIGH
    if _aware(b.next_review_at) > latest:
        b.next_review_at = latest


def reason_keys(db: Session, b: Business, *, today: date | None = None) -> list[str]:
    """Why the rules would rate this business high now, as ``code`` or
    ``code:what``."""
    today = today or datetime.now(UTC).date()
    officers = (
        db.query(BusinessOfficer)
        .filter(BusinessOfficer.business_id == b.id, BusinessOfficer.removed_at.is_(None))
        .all()
    )
    keys: set[str] = set()
    for o in officers:
        if o.is_pep:
            keys.add(f"pep_officer:{o.id}")
        if (o.nationality or "").upper() != "NG":
            keys.add(f"foreign_officer:{o.id}")
        if o.screening in _MATCHED:
            keys.add(f"screening_match:{o.id}")
    if business_screening.business_name_status(db, b.id) in _MATCHED:
        keys.add("screening_match:name")
    if b.industry in HIGH_RISK_INDUSTRIES:
        keys.add(f"high_risk_industry:{b.industry}")
    if today - b.date_of_registration < NEW_BUSINESS_AGE:
        keys.add("new_business")
    return sorted(keys)


def _codes(keys: list[str]) -> list[str]:
    return sorted({k.split(":", 1)[0] for k in keys})


def _events(db: Session, business_id: UUID) -> list[BusinessRiskRatingEvent]:
    return (
        db.query(BusinessRiskRatingEvent)
        .filter(BusinessRiskRatingEvent.business_id == business_id)
        .order_by(BusinessRiskRatingEvent.created_at.desc())
        .all()
    )


def history(db: Session, business_id: UUID) -> list[dict]:
    return [
        {
            "id": str(e.id),
            "from_rating": e.from_rating,
            "to_rating": e.to_rating,
            "reasons": _codes(e.reasons or []),
            "actor_type": e.actor_type,
            "actor_id": str(e.actor_admin_id) if e.actor_admin_id else None,
            "approval_id": str(e.approval_id) if e.approval_id else None,
            "note": e.note,
            "created_at": _aware(e.created_at).isoformat() if e.created_at else None,
        }
        for e in _events(db, business_id)[:100]
    ]


def _write(
    db: Session,
    b: Business,
    to_rating: str,
    keys: list[str],
    *,
    actor: AdminUser | None,
    note: str | None,
    now: datetime,
    approval_id: UUID | None = None,
    request: Any = None,
) -> BusinessRiskRatingEvent:
    before = b.risk_rating
    event = BusinessRiskRatingEvent(
        business_id=b.id,
        from_rating=before,
        to_rating=to_rating,
        reasons=keys,
        actor_type=(BusinessActorType.admin if actor else BusinessActorType.system).value,
        actor_admin_id=actor.id if actor else None,
        approval_id=approval_id,
        note=note,
        created_at=now,
    )
    db.add(event)
    b.risk_rating = to_rating
    _shorten_review(b, now)
    db.flush()
    if actor is not None:
        AdminAuditService.record(
            db,
            actor=actor,
            action="business.risk_rating",
            target_type="business",
            target_id=str(b.id),
            before={"risk_rating": before},
            after={"risk_rating": to_rating, "reasons": _codes(keys)},
            reason=note,
            approval_id=approval_id,
            request=request,
        )
    return event


def apply_rules(db: Session, b: Business, *, now: datetime | None = None) -> bool:
    """Recompute. Raises to high for a reason not accepted by an approved
    lowering; never lowers. Flushes, does not commit. True when it changed the
    rating."""
    if b.status in FINISHED_STATUSES:
        return False
    now = now or datetime.now(UTC)
    db.flush()
    keys = reason_keys(db, b, today=now.date())
    codes = _codes(keys)
    events = _events(db, b.id)
    changed = False
    if b.risk_rating != HIGH:
        lowered = next((e for e in events if e.from_rating == HIGH and e.to_rating != HIGH), None)
        accepted = set(lowered.reasons or []) if lowered else set()
        if set(keys) - accepted:
            _write(db, b, HIGH, keys, actor=None, note=None, now=now)
            changed = True
    else:
        seen = {k for e in events for k in e.reasons or []}
        if set(keys) - seen:
            # New evidence on an already high business: recorded, so a lowering
            # asked for before it cannot be approved over it.
            _write(db, b, HIGH, keys, actor=None, note=None, now=now)
    if list(b.risk_reasons or []) != codes:
        b.risk_reasons = codes
    db.flush()
    return changed


def raise_for_screening(
    db: Session, b: Business, *, actor: AdminUser, note: str, now: datetime | None = None
) -> None:
    """A confirmed sanctions match: high whatever was accepted before."""
    now = now or datetime.now(UTC)
    keys = reason_keys(db, b, today=now.date())
    _write(db, b, HIGH, keys, actor=actor, note=note[:REASON_MAX], now=now)
    b.risk_reasons = _codes(keys)


def _lock(db: Session, business_id: UUID | str) -> Business:
    try:
        bid = UUID(str(business_id))
    except ValueError:
        raise BusinessRiskError("BUSINESS_NOT_FOUND", 404, "Business not found.") from None
    b = db.query(Business).filter(Business.id == bid).populate_existing().with_for_update().first()
    if b is None:
        raise BusinessRiskError("BUSINESS_NOT_FOUND", 404, "Business not found.")
    return b


def change_rating(
    db: Session,
    *,
    actor: AdminUser,
    business_id: UUID,
    rating: str,
    reason: str,
    request: Any = None,
) -> AdminApproval | None:
    """Set by hand. Commits. Lowering from high returns a pending approval."""
    reason = (reason or "").strip()[:REASON_MAX]
    if len(reason) < REASON_MIN:
        raise BusinessRiskError(
            "REASON_REQUIRED", 422, f"Write a reason of at least {REASON_MIN} characters."
        )
    if rating not in RATINGS:
        raise BusinessRiskError(
            "RISK_RATING_INVALID", 422, "Choose low, medium or high.", {"allowed": list(RATINGS)}
        )
    b = _lock(db, business_id)
    current = b.risk_rating
    if current == rating:
        db.rollback()
        raise BusinessRiskError(
            "RISK_RATING_UNCHANGED", 409, "The rating is already set to that value."
        )
    if current == HIGH:
        db.rollback()  # the approvals inbox takes its own locks
        from app.services.admin_approval_service import AdminApprovalService  # noqa: PLC0415

        return AdminApprovalService.request(
            db,
            actor=actor,
            action_type="business.risk_lower",
            payload={"business_id": str(business_id), "to_rating": rating},
            reason=reason,
            request=request,
        )
    now = datetime.now(UTC)
    _write(db, b, rating, reason_keys(db, b), actor=actor, note=reason, now=now, request=request)
    db.commit()
    return None


# ── approval action ``business.risk_lower`` ──────────────────────────────


def validate_lower(db: Session, payload: dict, actor: AdminUser) -> dict:
    if set(payload) != {"business_id", "to_rating"}:
        raise AdminApprovalError(
            "APPROVAL_PAYLOAD_INVALID", 422, "Payload must have exactly: business_id, to_rating."
        )
    if payload["to_rating"] not in ("low", "medium"):
        raise AdminApprovalError("RISK_RATING_INVALID", 422, "Choose low or medium.")
    try:
        bid = UUID(str(payload["business_id"]))
    except ValueError:
        raise AdminApprovalError(
            "APPROVAL_PAYLOAD_INVALID", 422, "business_id is not valid."
        ) from None
    b = db.get(Business, bid)
    if b is None:
        raise AdminApprovalError("BUSINESS_NOT_FOUND", 404, "Business not found.")
    if b.risk_rating != HIGH:
        raise AdminApprovalError("RISK_RATING_NOT_HIGH", 409, "Only a high rating needs approval.")
    return {"business_id": str(b.id), "to_rating": payload["to_rating"]}


def execute_lower(
    db: Session, approval: AdminApproval, approver: AdminUser, ctx: ExecContext
) -> None:
    try:
        b = _lock(db, approval.payload["business_id"])
    except BusinessRiskError as exc:
        raise AdminApprovalError(exc.code, exc.status, exc.message) from None
    if b.risk_rating != HIGH:
        raise AdminApprovalError("RISK_RATING_NOT_HIGH", 409, "The rating is no longer high.")
    now = datetime.now(UTC)
    keys = reason_keys(db, b, today=now.date())
    seen_then = {
        k
        for e in _events(db, b.id)
        if _aware(e.created_at) <= _aware(approval.requested_at)
        for k in e.reasons or []
    }
    newer = any(
        e.to_rating == HIGH and _aware(e.created_at) > _aware(approval.requested_at)
        for e in _events(db, b.id)
    )
    if newer or set(keys) - seen_then:
        raise AdminApprovalError(
            "RISK_RATING_NEW_EVIDENCE",
            409,
            "There is a new risk reason since this request. Ask again if still right.",
        )
    _write(
        db,
        b,
        approval.payload["to_rating"],
        keys,
        actor=approver,
        note=approval.reason or "approved",
        now=now,
        approval_id=approval.id,
        request=ctx.request,
    )
    b.risk_reasons = _codes(keys)
