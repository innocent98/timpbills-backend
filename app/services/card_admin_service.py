"""Admin control of virtual cards and "Report a problem" (plan Task C8).

- **See** a user's cards (``cards.read``: support, compliance, super admin).
  Need to know: why a card is held (an admin hold's reason, the user's access
  reason, the last converge error) is shown only to ``cards.freeze``
  (compliance, super admin). Support sees that the card is held, never why.
- **Hold and lift** a card for compliance (``cards.freeze``). The hold is its
  own column set (``admin_hold_*``), so the compliance converge keeps the card
  frozen while it is set, whatever the user's access state, and lifting it
  never lifts a hold that comes from the access state (Review Focus 3).
- **Empty a held card** (``card.unfund``): ``funds.hold`` asks, a different
  admin with ``funds.hold`` approves (never break glass). The approval marks the
  card; the worker moves the money (``CardFundingService.unfund_for_admin``).
- **Payment reports** the user sends (``card_payment_reports``): the user files
  one (``not_recognised`` also freezes the card), support works it
  (``reports.resolve``).

Every admin write records an audit row in the same transaction as the change.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminUser
from app.db.models.card import (
    OPEN_REPORT_STATUSES,
    REPORT_STATUSES,
    Card,
    CardPayment,
    CardPaymentReport,
    CardTransfer,
)
from app.db.models.user import User
from app.services.admin_approval_service import (
    AdminApprovalError,
    AdminApprovalService,
    ExecContext,
)
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_permissions import has_permission
from app.services.card_alerts import card_alert
from app.services.card_errors import CardError, CardNotFound
from app.services.card_freeze_service import CardFreezeService, settled_status
from app.services.card_funding_service import ADMIN_UNFUNDABLE, OPEN, enqueue_admin_unfund
from app.services.card_payment_service import payment_view
from app.services.card_service import USER_STATUS

# Holdable by an admin: a live card that can still spend. A creating card is
# not active at Anchor yet; a closing card is being emptied and cancelled.
HOLDABLE = ("active", "frozen", "compliance_frozen")
# Marks a hold placed on our side whose Anchor freeze has not been confirmed
# yet: the converge treats it as a retry and calls Anchor.
AWAITING_ANCHOR = "awaiting_anchor"
REPORT_SENT_MESSAGE = "Thanks. Our team will look into this and get back to you."
CLOSED_REPORT_STATUSES = tuple(s for s in REPORT_STATUSES if s not in OPEN_REPORT_STATUSES)
# Allowed moves of a report's status.
REPORT_MOVES = {
    "open": {"with_anchor", "resolved", "rejected"},
    "with_anchor": {"resolved", "rejected"},
}


class CardAdminError(Exception):
    def __init__(self, code: str, status: int, message: str, details: dict | None = None) -> None:
        super().__init__(code)
        self.code, self.status, self.message, self.details = code, status, message, details


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat()


def _money(v: Any) -> str:
    return str(Decimal(v or 0).quantize(Decimal("0.01")))


def _card_not_found() -> CardAdminError:
    return CardAdminError("CARD_NOT_FOUND", 404, "Card not found")


def _clean_reason(reason: str | None) -> str:
    reason = (reason or "").strip()
    if len(reason) < 3:
        raise CardAdminError(
            "REASON_REQUIRED", 422, "A reason of at least 3 characters is required."
        )
    return reason


# ── the admin card view ─────────────────────────────────────────────────────


def admin_card_view(db: Session, card: Card, viewer: AdminUser) -> dict[str, Any]:
    """A card for the console. Never a card number. ``compliance`` is None for
    a viewer without ``cards.freeze`` (need to know, tipping off)."""
    open_moves = (
        db.query(func.count(CardTransfer.id))
        .filter(CardTransfer.card_id == card.id, CardTransfer.status.in_(OPEN))
        .scalar()
    )
    view: dict[str, Any] = {
        "id": str(card.id),
        "user_id": str(card.user_id),
        "status": card.status,
        "app_status": USER_STATUS[card.status],
        "frozen_by_user": card.user_frozen_at is not None,
        "held_for_compliance": card.compliance_frozen_at is not None,
        "last4": card.last4,
        "masked_pan": card.masked_pan,
        "brand": card.brand,
        "currency": card.currency,
        "balance": _money(card.balance_cached),
        "balance_checked_at": _iso(card.balance_checked_at),
        "open_transfers": int(open_moves or 0),
        "admin_unfund_pending": card.admin_unfund_at is not None,
        "created_at": _iso(card.created_at),
        "activated_at": _iso(card.activated_at),
        "failed_at": _iso(card.failed_at),
        "failure_reason": card.failure_reason,
        "terminate_requested_at": _iso(card.terminate_requested_at),
        "terminated_at": _iso(card.terminated_at),
        "compliance": None,
    }
    if has_permission(viewer.role, "cards.freeze"):
        user = db.get(User, card.user_id)
        view["compliance"] = {
            "frozen_at": _iso(card.compliance_frozen_at),
            "last_error": card.compliance_freeze_error,
            "admin_hold": (
                {
                    "at": _iso(card.admin_hold_at),
                    "reason": card.admin_hold_reason,
                    "by": str(card.admin_hold_by) if card.admin_hold_by else None,
                }
                if card.admin_hold_at is not None
                else None
            ),
            "access_state": user.access_state.value if user and user.access_state else None,
            "access_reason_code": user.access_reason_code if user else None,
            "terminate_reason": card.terminate_reason,
        }
    return view


def list_user_cards(db: Session, user_id: UUID, viewer: AdminUser) -> list[dict[str, Any]]:
    if db.get(User, user_id) is None:
        raise CardAdminError("USER_NOT_FOUND", 404, "User not found")
    cards = (
        db.query(Card)
        .filter(Card.user_id == user_id)
        .order_by(Card.created_at.desc(), Card.id)
        .all()
    )
    return [admin_card_view(db, c, viewer) for c in cards]


# ── hold and lift ───────────────────────────────────────────────────────────


def _lock(db: Session, card_id: UUID) -> Card:
    card = db.execute(
        select(Card)
        .where(Card.id == card_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if card is None:
        db.rollback()
        raise _card_not_found()
    return card


def _hold_state(card: Card) -> dict[str, Any]:
    return {
        "status": card.status,
        "held_for_compliance": card.compliance_frozen_at is not None,
        "admin_hold": card.admin_hold_at is not None,
    }


async def compliance_freeze(
    db: Session,
    *,
    actor: AdminUser,
    card_id: UUID,
    reason: str,
    freezer: CardFreezeService,
    request: Any = None,
) -> str:
    """Hold the card for compliance. Our side first, in the audit's
    transaction (fail closed), then the converge freezes it at Anchor. Returns
    the converge outcome (``failed`` keeps the card held here and alerts ops)."""
    reason = _clean_reason(reason)
    card = _lock(db, card_id)
    if card.status not in HOLDABLE:
        db.rollback()
        raise CardAdminError(
            "CARD_NOT_HOLDABLE",
            409,
            "Only an active or frozen card can be held.",
            {"status": card.status},
        )
    if card.admin_hold_at is not None:
        db.rollback()
        raise CardAdminError("CARD_ALREADY_HELD", 409, "This card is already held by an admin.")
    before = _hold_state(card)
    now = _now()
    card.admin_hold_at, card.admin_hold_reason, card.admin_hold_by = now, reason, actor.id
    if card.compliance_frozen_at is None:
        card.compliance_frozen_at = now
        card.compliance_freeze_error = AWAITING_ANCHOR
    card.status = settled_status(card)
    AdminAuditService.record(
        db,
        actor=actor,
        action="card.compliance_freeze",
        target_type="card",
        target_id=str(card.id),
        before=before,
        after=_hold_state(card),
        reason=reason,
        request=request,
    )
    db.commit()
    return await freezer.converge(card.user_id)


async def compliance_unfreeze(
    db: Session,
    *,
    actor: AdminUser,
    card_id: UUID,
    reason: str,
    freezer: CardFreezeService,
    request: Any = None,
) -> str:
    """Lift an admin's hold. The converge then unfreezes the card at Anchor
    only if the user's access state allows it and the user has not frozen the
    card too; a hold from the access state is lifted by reactivating the user."""
    reason = _clean_reason(reason)
    card = _lock(db, card_id)
    if card.admin_hold_at is None:
        db.rollback()
        raise CardAdminError("CARD_NOT_HELD", 409, "This card has no admin hold to lift.")
    before = _hold_state(card)
    card.admin_hold_at = card.admin_hold_reason = card.admin_hold_by = None
    AdminAuditService.record(
        db,
        actor=actor,
        action="card.compliance_unfreeze",
        target_type="card",
        target_id=str(card.id),
        before=before,
        after=_hold_state(card),
        reason=reason,
        request=request,
    )
    db.commit()
    return await freezer.converge(card.user_id)


# ── an approved admin unfund ────────────────────────────────────────────────


def request_unfund(
    db: Session, *, actor: AdminUser, card_id: UUID, reason: str, request: Any = None
) -> AdminApproval:
    """Ask for a ``card.unfund``. A different admin must approve it."""
    card = db.get(Card, card_id)
    if card is None:
        raise _card_not_found()
    return AdminApprovalService.request(
        db,
        actor=actor,
        action_type="card.unfund",
        payload={"card_id": str(card.id), "user_id": str(card.user_id)},
        reason=reason,
        request=request,
    )


def _unfundable(db: Session, card: Card | None) -> Card:
    if card is None:
        raise AdminApprovalError("CARD_NOT_FOUND", 404, "Card not found")
    if card.status not in ADMIN_UNFUNDABLE or not card.anchor_card_id:
        raise AdminApprovalError(
            "CARD_NOT_UNFUNDABLE",
            409,
            "This card cannot be emptied now.",
            {"status": card.status},
        )
    if card.compliance_frozen_at is None:
        raise AdminApprovalError(
            "CARD_NOT_HELD",
            409,
            "This card is not held. The user can move its money to their balance.",
        )
    if card.admin_unfund_at is not None:
        raise AdminApprovalError(
            "CARD_UNFUND_PENDING", 409, "An approved move of this card's money is still running."
        )
    return card


def validate_unfund(db: Session, payload: dict, actor: AdminUser) -> dict:
    if set(payload) != {"card_id", "user_id"}:
        raise AdminApprovalError(
            "APPROVAL_PAYLOAD_INVALID", 422, "Payload must have exactly: card_id, user_id."
        )
    try:
        card_id = UUID(str(payload["card_id"]))
    except ValueError:
        raise AdminApprovalError("CARD_NOT_FOUND", 404, "Card not found") from None
    card = _unfundable(db, db.get(Card, card_id))
    if str(card.user_id) != str(payload["user_id"]):
        raise AdminApprovalError(
            "APPROVAL_PAYLOAD_INVALID", 422, "user_id does not match the card."
        )
    return {"card_id": str(card.id), "user_id": str(card.user_id)}


def execute_unfund(
    db: Session, approval: AdminApproval, approver: AdminUser, ctx: ExecContext
) -> None:
    """Mark the card (durable) and queue the worker after the commit. The money
    moves in ``unfund_for_admin``, under the user's money lock, never here."""
    try:
        card_id = UUID(str(approval.payload["card_id"]))
    except ValueError:
        raise AdminApprovalError("CARD_NOT_FOUND", 404, "Card not found") from None
    card = _unfundable(
        db,
        db.execute(
            select(Card)
            .where(Card.id == card_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none(),
    )
    card.admin_unfund_at = _now()
    AdminAuditService.record(
        db,
        actor=approver,
        action="card.unfund",
        target_type="card",
        target_id=str(card.id),
        before={"balance": _money(card.balance_cached)},
        after={"admin_unfund_pending": True},
        reason=approval.reason,
        approval_id=approval.id,
        request=ctx.request,
    )
    ctx.after_commit.append(lambda: enqueue_admin_unfund(card_id))


# ── payment reports: the user's side ────────────────────────────────────────


class CardPaymentNotFound(CardError):
    status, code = 404, "CARD_PAYMENT_NOT_FOUND"
    message = "We could not find that payment."


class CardReportExists(CardError):
    status, code = 409, "CARD_REPORT_EXISTS"
    message = "You have already reported this payment. Our team is looking into it."


def report_view(r: CardPaymentReport) -> dict[str, Any]:
    return {
        "id": str(r.id),
        "payment_id": str(r.card_payment_id),
        "reason": r.reason,
        "note": r.note,
        "status": r.status,
        "created_at": _iso(r.created_at),
    }


async def file_report(
    db: Session,
    *,
    user: User,
    card_id: UUID,
    payment_id: UUID,
    reason: str,
    note: str | None,
    freezer: CardFreezeService,
) -> tuple[CardPaymentReport, bool]:
    """The user's "Report a problem" (C14). Returns the report and whether the
    card was frozen by it. ``not_recognised`` freezes the card (a user freeze:
    the user can lift it); a freeze that fails never loses the report."""
    card = db.get(Card, card_id)
    if card is None or card.user_id != user.id:
        raise CardNotFound()
    payment = db.get(CardPayment, payment_id)
    if payment is None or payment.card_id != card.id:
        raise CardPaymentNotFound()
    open_one = (
        db.query(CardPaymentReport.id)
        .filter(
            CardPaymentReport.card_payment_id == payment.id,
            CardPaymentReport.status.in_(OPEN_REPORT_STATUSES),
        )
        .first()
    )
    if open_one is not None:
        raise CardReportExists()
    report = CardPaymentReport(
        card_payment_id=payment.id,
        user_id=user.id,
        reason=reason,
        note=(note or "").strip() or None,
        status="open",
    )
    db.add(report)
    try:
        db.commit()
    except IntegrityError:
        # Two taps at once: the partial unique index keeps one open report.
        db.rollback()
        raise CardReportExists() from None
    db.refresh(report)
    log.info("card_payment_reported report=%s card=%s reason=%s", report.id, card.id, reason)
    frozen = False
    if reason == "not_recognised" and card.status == "active" and card.user_frozen_at is None:
        try:
            await freezer.freeze(user, card.id)
            frozen = True
        except CardError as exc:
            card_alert(
                "card_report_freeze_failed",
                f"card={card.id} report={report.id} err={exc.code}",
                hint="The user reported a payment they do not recognise and the card did not "
                "freeze. Freeze it from the console.",
            )
    return report, frozen


# ── payment reports: the console ────────────────────────────────────────────


def _admin_report_view(db: Session, r: CardPaymentReport, payment: CardPayment) -> dict[str, Any]:
    return {
        **report_view(r),
        "user_id": str(r.user_id),
        "card_id": str(payment.card_id),
        "resolution_note": r.resolution_note,
        "admin_id": str(r.admin_id) if r.admin_id else None,
        "resolved_at": _iso(r.resolved_at),
        "updated_at": _iso(r.updated_at),
        "payment": payment_view(payment),
    }


def list_reports(
    db: Session, *, status: str | None, user_id: UUID | None, limit: int, offset: int
) -> dict[str, Any]:
    q = db.query(CardPaymentReport, CardPayment).join(
        CardPayment, CardPayment.id == CardPaymentReport.card_payment_id
    )
    if status is not None:
        if status not in REPORT_STATUSES:
            raise CardAdminError(
                "INVALID_STATUS", 422, "Unknown report status.", {"allowed": list(REPORT_STATUSES)}
            )
        q = q.filter(CardPaymentReport.status == status)
    if user_id is not None:
        q = q.filter(CardPaymentReport.user_id == user_id)
    total = q.count()
    rows = (
        q.order_by(CardPaymentReport.created_at.desc(), CardPaymentReport.id)
        .offset(offset)
        .limit(limit)
        .all()
    )
    return {
        "items": [_admin_report_view(db, r, p) for r, p in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def update_report(
    db: Session,
    *,
    actor: AdminUser,
    report_id: UUID,
    status: str,
    resolution_note: str | None,
    request: Any = None,
) -> dict[str, Any]:
    report = db.execute(
        select(CardPaymentReport)
        .where(CardPaymentReport.id == report_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if report is None:
        db.rollback()
        raise CardAdminError("REPORT_NOT_FOUND", 404, "Report not found")
    allowed = REPORT_MOVES.get(report.status, set())
    if status not in allowed:
        db.rollback()
        raise CardAdminError(
            "REPORT_STATUS_INVALID",
            409,
            f"A report that is {report.status} cannot become {status}.",
            {"from": report.status, "allowed": sorted(allowed)},
        )
    note = (resolution_note or "").strip() or None
    if status in CLOSED_REPORT_STATUSES and (note is None or len(note) < 3):
        db.rollback()
        raise CardAdminError(
            "REASON_REQUIRED", 422, "A resolution note of at least 3 characters is required."
        )
    before = {"status": report.status}
    report.status = status
    if note is not None:
        report.resolution_note = note
    report.admin_id = actor.id
    if status in CLOSED_REPORT_STATUSES:
        report.resolved_at = _now()
    AdminAuditService.record(
        db,
        actor=actor,
        action="card_report.update",
        target_type="card_payment_report",
        target_id=str(report.id),
        before=before,
        after={"status": status},
        reason=note,
        request=request,
    )
    db.commit()
    payment = db.get(CardPayment, report.card_payment_id)
    return _admin_report_view(db, report, payment)


__all__ = [
    "REPORT_SENT_MESSAGE",
    "CardAdminError",
    "CardPaymentNotFound",
    "CardReportExists",
    "admin_card_view",
    "compliance_freeze",
    "compliance_unfreeze",
    "execute_unfund",
    "file_report",
    "list_reports",
    "list_user_cards",
    "report_view",
    "request_unfund",
    "update_report",
    "validate_unfund",
]
