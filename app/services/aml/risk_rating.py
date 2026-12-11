"""Customer AML risk rating (AML plan 4.3 and Baseline 5.4, Task 8).

``users.aml_risk_rating`` is ``low | medium | high`` (default low). It is
raised to ``high`` by a confirmed sanctions or PEP screening match or by a
case decision that acts on the customer, and set by compliance by hand.
Lowering it from ``high`` needs a second admin (approval ``user.risk_lower``).
Every change writes ``user_risk_rating_events`` (append only) and an audit row
in the same transaction. Internal only: never shown to the customer.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminUser
from app.db.models.aml_case import RISK_RATINGS, UserRiskRatingEvent
from app.db.models.user import User
from app.services.admin_approval_service import AdminApprovalError, ExecContext
from app.services.admin_audit_service import AdminAuditService

_ORDER = {r: i for i, r in enumerate(RISK_RATINGS)}
REASON_MIN = 10
REASON_MAX = 1000


class RiskRatingError(Exception):
    def __init__(self, code: str, status: int, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.code, self.status, self.message, self.details = code, status, message, details or {}


def _clean_reason(reason: str | None) -> str:
    text = (reason or "").strip()
    if len(text) < REASON_MIN:
        raise RiskRatingError(
            "REASON_REQUIRED", 422, f"Write a reason of at least {REASON_MIN} characters."
        )
    return text[:REASON_MAX]


def _user(db: Session, user_id: UUID | str, *, lock: bool = False) -> User:
    try:
        uid = UUID(str(user_id))
    except ValueError:
        raise RiskRatingError("USER_NOT_FOUND", 404, "User not found") from None
    q = db.query(User).filter(User.id == uid)
    user = (q.with_for_update() if lock else q).first()
    if user is None:
        raise RiskRatingError("USER_NOT_FOUND", 404, "User not found")
    return user


def history(db: Session, user_id: UUID) -> list[dict]:
    rows = (
        db.query(UserRiskRatingEvent)
        .filter(UserRiskRatingEvent.user_id == user_id)
        .order_by(UserRiskRatingEvent.created_at.desc())
        .limit(100)
        .all()
    )
    return [
        {
            "id": str(r.id),
            "from_rating": r.from_rating,
            "to_rating": r.to_rating,
            "source": r.source,
            "reason": r.reason,
            "actor_id": str(r.actor_id) if r.actor_id else None,
            "case_id": str(r.case_id) if r.case_id else None,
            "screening_result_id": str(r.screening_result_id) if r.screening_result_id else None,
            "approval_id": str(r.approval_id) if r.approval_id else None,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


def apply_rating(
    db: Session,
    *,
    user: User,
    to_rating: str,
    source: str,
    reason: str,
    actor: AdminUser | None,
    case_id: UUID | None = None,
    screening_result_id: UUID | None = None,
    approval_id: UUID | None = None,
    request: Any = None,
    record_same: bool = False,
) -> UserRiskRatingEvent | None:
    """Write the change, its history row and its audit row. Flushes, does not
    commit. None when the rating is already ``to_rating``, unless
    ``record_same`` (a new trigger on an already high rating is evidence)."""
    if to_rating not in RISK_RATINGS:
        raise RiskRatingError(
            "RISK_RATING_INVALID", 422, "Choose low, medium or high.", {"allowed": RISK_RATINGS}
        )
    before = user.aml_risk_rating or "low"
    if before == to_rating and not record_same:
        return None
    event = UserRiskRatingEvent(
        user_id=user.id,
        from_rating=before,
        to_rating=to_rating,
        source=source,
        reason=reason[:REASON_MAX],
        actor_id=actor.id if actor else None,
        case_id=case_id,
        screening_result_id=screening_result_id,
        approval_id=approval_id,
    )
    user.aml_risk_rating = to_rating
    db.add(event)
    db.flush()
    if actor is not None:
        AdminAuditService.record(
            db,
            actor=actor,
            action="user.risk_rating",
            target_type="user",
            target_id=str(user.id),
            before={"aml_risk_rating": before},
            after={
                "aml_risk_rating": to_rating,
                "source": source,
                "case_id": str(case_id) if case_id else None,
                "screening_result_id": str(screening_result_id) if screening_result_id else None,
            },
            reason=reason[:REASON_MAX],
            approval_id=approval_id,
            request=request,
        )
    return event


def raise_to_high(
    db: Session,
    *,
    user_id: UUID,
    source: str,
    reason: str,
    actor: AdminUser | None,
    case_id: UUID | None = None,
    screening_result_id: UUID | None = None,
    request: Any = None,
) -> UserRiskRatingEvent | None:
    """Raise only (never lowers). Flushes, does not commit. On an already high
    rating the trigger is still recorded (high to high), so a lowering that
    was asked for before it cannot be approved over the new evidence."""
    user = _user(db, user_id, lock=True)
    return apply_rating(
        db,
        user=user,
        to_rating="high",
        record_same=True,
        source=source,
        reason=reason,
        actor=actor,
        case_id=case_id,
        screening_result_id=screening_result_id,
        request=request,
    )


def change_rating(
    db: Session, *, actor: AdminUser, user_id: UUID | str, rating: str, reason: str, request=None
) -> UserRiskRatingEvent | AdminApproval | None:
    """Compliance sets the rating by hand. Raising, or moving between low and
    medium, applies at once; lowering from ``high`` returns a pending
    ``user.risk_lower`` approval instead. Flushes, does not commit (the
    approval service commits its own row)."""
    reason = _clean_reason(reason)
    if rating not in RISK_RATINGS:
        raise RiskRatingError(
            "RISK_RATING_INVALID", 422, "Choose low, medium or high.", {"allowed": RISK_RATINGS}
        )
    user = _user(db, user_id, lock=True)
    current = user.aml_risk_rating or "low"
    if current == rating:
        raise RiskRatingError(
            "RISK_RATING_UNCHANGED",
            409,
            "The rating is already set to that value.",
            {"aml_risk_rating": current},
        )
    if current == "high" and _ORDER[rating] < _ORDER["high"]:
        from app.services.admin_approval_service import AdminApprovalService  # noqa: PLC0415

        return AdminApprovalService.request(
            db,
            actor=actor,
            action_type="user.risk_lower",
            payload={"user_id": str(user.id), "to_rating": rating},
            reason=reason,
            request=request,
        )
    return apply_rating(
        db,
        user=user,
        to_rating=rating,
        source="manual",
        reason=reason,
        actor=actor,
        request=request,
    )


# ── approval action ``user.risk_lower`` ──────────────────────────────────


def validate_lower(db: Session, payload: dict, actor: AdminUser) -> dict:
    if set(payload) != {"user_id", "to_rating"}:
        raise AdminApprovalError(
            "APPROVAL_PAYLOAD_INVALID", 422, "Payload must have exactly: user_id, to_rating."
        )
    if payload["to_rating"] not in ("low", "medium"):
        raise AdminApprovalError("RISK_RATING_INVALID", 422, "Choose low or medium.")
    try:
        user = _user(db, payload["user_id"])
    except RiskRatingError as exc:
        raise AdminApprovalError(exc.code, exc.status, exc.message) from None
    if (user.aml_risk_rating or "low") != "high":
        raise AdminApprovalError("RISK_RATING_NOT_HIGH", 409, "Only a high rating needs approval.")
    return {"user_id": str(user.id), "to_rating": payload["to_rating"]}


def execute_lower(
    db: Session, approval: AdminApproval, approver: AdminUser, ctx: ExecContext
) -> None:
    user = _user(db, approval.payload["user_id"], lock=True)
    if (user.aml_risk_rating or "low") != "high":
        # Changed since the request: the approval is stale, nothing to lower.
        raise AdminApprovalError("RISK_RATING_NOT_HIGH", 409, "The rating is no longer high.")
    newer = (
        db.query(UserRiskRatingEvent.id)
        .filter(
            UserRiskRatingEvent.user_id == user.id,
            UserRiskRatingEvent.to_rating == "high",
            UserRiskRatingEvent.created_at > approval.requested_at,
        )
        .first()
    )
    if newer is not None:
        # New evidence (a case decision or a confirmed match) arrived after
        # the request: the approval no longer reflects the file.
        raise AdminApprovalError(
            "RISK_RATING_NEW_EVIDENCE", 409,
            "The rating was raised again after this request. Ask again if still right.",
        )
    apply_rating(
        db,
        user=user,
        to_rating=approval.payload["to_rating"],
        source="approval",
        reason=approval.reason or "approved",
        actor=approver,
        approval_id=approval.id,
        request=ctx.request,
    )
