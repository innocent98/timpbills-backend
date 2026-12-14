"""Watch list edits and screening resolutions (AML plan 4.7, Task 10).

Adding or removing a watch list entry is a two person action (plan 4.8:
compliance requests, a super admin approves; N8): the endpoints create an
``admin_approvals`` row (``watchlist.add`` / ``watchlist.remove``) and the
entry changes only when a second admin approves. The approval payload never
holds a full account number or phone: ``validate_add`` turns the typed value
into its keyed hash and a masked form before the request is stored.

Resolving a screening match (``false_positive`` or ``confirmed``) is a single
compliance action with a fresh second factor, audited in the same transaction.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminUser
from app.db.models.screening_result import ScreeningResult
from app.db.models.user import User
from app.db.models.watchlist_entry import (
    WATCHLIST_KINDS,
    WATCHLIST_LIST_TYPES,
    WatchlistEntry,
)
from app.services.admin_approval_service import AdminApprovalError, ExecContext
from app.services.admin_audit_service import AdminAuditService
from app.services.aml.screening import WatchlistValueError, entry_key

NOTE_MIN, NOTE_MAX = 3, 1000
RESOLUTIONS = ("false_positive", "confirmed")


class ScreeningError(Exception):
    def __init__(self, code: str, status: int, message: str, details: dict | None = None) -> None:
        super().__init__(code)
        self.code, self.status, self.message, self.details = code, status, message, details


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _iso(dt: datetime | None) -> str | None:
    dt = _aware(dt)
    return dt.isoformat() if dt else None


def _invalid(message: str, field: str) -> AdminApprovalError:
    return AdminApprovalError("WATCHLIST_INVALID", 422, message, {"field": field})


def _live_entry(db: Session, kind: str, value_key: str) -> WatchlistEntry | None:
    return (
        db.query(WatchlistEntry)
        .filter(
            WatchlistEntry.kind == kind,
            WatchlistEntry.value_key == value_key,
            WatchlistEntry.removed_at.is_(None),
        )
        .first()
    )


def entry_status(e: WatchlistEntry, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    if e.removed_at is not None:
        return "removed"
    expires = _aware(e.expires_at)
    if expires is not None and expires <= now:
        return "expired"
    return "active"


def entry_dict(e: WatchlistEntry, now: datetime | None = None) -> dict:
    """What compliance sees: the masked value, never the keyed hash."""
    return {
        "id": str(e.id),
        "kind": e.kind,
        "display": e.display,
        "subject": e.subject,
        "list_type": e.list_type,
        "note": e.note,
        "status": entry_status(e, now),
        "added_by": str(e.added_by),
        "approval_id": str(e.approval_id) if e.approval_id else None,
        "created_at": _iso(e.created_at),
        "expires_at": _iso(e.expires_at),
        "removed_at": _iso(e.removed_at),
        "removed_by": str(e.removed_by) if e.removed_by else None,
        "removal_reason": e.removal_reason,
    }


def result_dict(r: ScreeningResult) -> dict:
    return {
        "id": str(r.id),
        "subject_type": r.subject_type,
        "subject_id": r.subject_id,
        "user_id": str(r.user_id) if r.user_id else None,
        "context": r.context,
        "provider": r.provider,
        "outcome": r.outcome,
        "matches": list(r.matches or []),
        "alert_id": str(r.alert_id) if r.alert_id else None,
        "transaction_hold_id": str(r.transaction_hold_id) if r.transaction_hold_id else None,
        "checked_at": _iso(r.checked_at),
        "checked_by": str(r.checked_by) if r.checked_by else None,
        "resolution": r.resolution,
        "resolved_by": str(r.resolved_by) if r.resolved_by else None,
        "resolved_at": _iso(r.resolved_at),
        "resolution_note": r.resolution_note,
    }


# ── watchlist.add ────────────────────────────────────────────────────────

_ADD_REQUIRED = {"kind", "value", "list_type", "note"}
_ADD_OPTIONAL = {"subject", "expires_at"}


def validate_add(db: Session, payload: dict, actor: AdminUser) -> dict:
    keys = set(payload)
    if not _ADD_REQUIRED <= keys or keys - _ADD_REQUIRED - _ADD_OPTIONAL:
        raise AdminApprovalError(
            "APPROVAL_PAYLOAD_INVALID",
            422,
            "Payload must have kind, value, list_type and note (subject and expires_at optional).",
        )
    kind, list_type = payload["kind"], payload["list_type"]
    if kind not in WATCHLIST_KINDS:
        raise _invalid(f"kind must be one of: {', '.join(WATCHLIST_KINDS)}.", "kind")
    if list_type not in WATCHLIST_LIST_TYPES:
        raise _invalid(f"list_type must be one of: {', '.join(WATCHLIST_LIST_TYPES)}.", "list_type")
    note = (payload.get("note") or "").strip()
    if not NOTE_MIN <= len(note) <= NOTE_MAX:
        raise _invalid(f"A note of {NOTE_MIN} to {NOTE_MAX} characters is required.", "note")
    subject = (payload.get("subject") or "").strip()[:160] or None
    try:
        value_key, display = entry_key(kind, str(payload.get("value") or ""))
    except WatchlistValueError as exc:
        raise _invalid(str(exc), "value") from None
    if kind == "user" and db.get(User, UUID(value_key.split(":", 1)[1])) is None:
        raise AdminApprovalError("USER_NOT_FOUND", 404, "User not found")
    expires_at = None
    if payload.get("expires_at"):
        try:
            expires_at = _aware(datetime.fromisoformat(str(payload["expires_at"])))
        except ValueError:
            raise _invalid("expires_at must be an ISO date and time.", "expires_at") from None
        if expires_at <= datetime.now(UTC):
            raise _invalid("expires_at must be in the future.", "expires_at")
    if _live_entry(db, kind, value_key) is not None:
        raise AdminApprovalError(
            "WATCHLIST_ENTRY_EXISTS", 409, "That value is already on the watch list."
        )
    return {
        "kind": kind,
        "value_key": value_key,
        "display": display,
        "subject": subject,
        "list_type": list_type,
        "note": note,
        "expires_at": expires_at.isoformat() if expires_at else None,
    }


def execute_add(
    db: Session, approval: AdminApproval, approver: AdminUser, ctx: ExecContext
) -> None:
    p = approval.payload
    if _live_entry(db, p["kind"], p["value_key"]) is not None:
        raise AdminApprovalError(
            "WATCHLIST_ENTRY_EXISTS", 409, "That value is already on the watch list."
        )
    entry = WatchlistEntry(
        kind=p["kind"],
        value_key=p["value_key"],
        display=p["display"],
        subject=p.get("subject"),
        list_type=p["list_type"],
        note=p["note"],
        added_by=approval.requested_by,
        approval_id=approval.id,
        created_at=datetime.now(UTC),
        expires_at=datetime.fromisoformat(p["expires_at"]) if p.get("expires_at") else None,
    )
    db.add(entry)
    db.flush()
    AdminAuditService.record(
        db,
        actor=approver,
        action="watchlist.add",
        target_type="watchlist",
        target_id=str(entry.id),
        after={
            "kind": entry.kind,
            "display": entry.display,
            "list_type": entry.list_type,
            "subject": entry.subject,
            "expires_at": p.get("expires_at"),
        },
        reason=approval.reason,
        approval_id=approval.id,
        request=ctx.request,
    )


def summarize_add(p: dict) -> dict:
    return {
        "kind": p["kind"],
        "display": p["display"],
        "list_type": p["list_type"],
        "subject": p.get("subject"),
        "expires_at": p.get("expires_at"),
    }


# ── watchlist.remove ─────────────────────────────────────────────────────


def _entry(db: Session, raw: Any) -> WatchlistEntry:
    try:
        entry_id = UUID(str(raw))
    except ValueError:
        raise AdminApprovalError("WATCHLIST_ENTRY_NOT_FOUND", 404, "Entry not found") from None
    entry = db.get(WatchlistEntry, entry_id)
    if entry is None:
        raise AdminApprovalError("WATCHLIST_ENTRY_NOT_FOUND", 404, "Entry not found")
    return entry


def validate_remove(db: Session, payload: dict, actor: AdminUser) -> dict:
    if set(payload) != {"entry_id"}:
        raise AdminApprovalError(
            "APPROVAL_PAYLOAD_INVALID", 422, "Payload must have exactly: entry_id."
        )
    entry = _entry(db, payload["entry_id"])
    if entry.removed_at is not None:
        raise AdminApprovalError("WATCHLIST_ENTRY_REMOVED", 409, "That entry is already removed.")
    return {"entry_id": str(entry.id), "kind": entry.kind, "display": entry.display}


def execute_remove(
    db: Session, approval: AdminApproval, approver: AdminUser, ctx: ExecContext
) -> None:
    entry = (
        db.query(WatchlistEntry)
        .filter(WatchlistEntry.id == UUID(approval.payload["entry_id"]))
        .with_for_update()
        .first()
    )
    if entry is None or entry.removed_at is not None:
        raise AdminApprovalError("WATCHLIST_ENTRY_REMOVED", 409, "That entry is already removed.")
    entry.removed_at = datetime.now(UTC)
    entry.removed_by = approval.requested_by
    entry.removal_approval_id = approval.id
    entry.removal_reason = approval.reason
    db.flush()
    AdminAuditService.record(
        db,
        actor=approver,
        action="watchlist.remove",
        target_type="watchlist",
        target_id=str(entry.id),
        before={"status": "active", "kind": entry.kind, "display": entry.display},
        after={"status": "removed"},
        reason=approval.reason,
        approval_id=approval.id,
        request=ctx.request,
    )


# ── screening resolution ─────────────────────────────────────────────────


def resolve_screening(
    db: Session,
    *,
    actor: AdminUser,
    result_id: UUID,
    resolution: str,
    note: str,
    request: Any = None,
    now: datetime | None = None,
) -> ScreeningResult:
    """Resolve an open match (flushed, not committed). ``false_positive`` on
    a user's own match lets their payments through the gate again; holds the
    gate already made stay in the holds queue for release or block."""
    if resolution not in RESOLUTIONS:
        raise ScreeningError(
            "SCREENING_RESOLUTION_INVALID",
            422,
            "Pick false_positive or confirmed.",
            {"allowed": list(RESOLUTIONS)},
        )
    note = (note or "").strip()
    if not NOTE_MIN <= len(note) <= NOTE_MAX:
        raise ScreeningError(
            "REASON_REQUIRED", 422, f"A note of {NOTE_MIN} to {NOTE_MAX} characters is required."
        )
    row = (
        db.query(ScreeningResult)
        .filter(ScreeningResult.id == result_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if row is None:
        raise ScreeningError("SCREENING_RESULT_NOT_FOUND", 404, "Screening result not found")
    if row.outcome != "match" or row.resolution != "open":
        raise ScreeningError(
            "SCREENING_NOT_OPEN",
            409,
            "Only an open match can be resolved.",
            {"resolution": row.resolution, "outcome": row.outcome},
        )
    if row.subject_type in ("business", "business_officer"):
        # The decision also rejects or suspends the business and moves its
        # officer's status: it is made on the business page (business plan B6).
        raise ScreeningError(
            "SCREENING_DECIDE_ON_BUSINESS",
            409,
            "Decide this match on the business page.",
        )
    now = now or datetime.now(UTC)
    row.resolution = resolution
    row.resolved_by = actor.id
    row.resolved_at = now
    row.resolution_note = note
    db.flush()
    AdminAuditService.record(
        db,
        actor=actor,
        action="screening.resolve",
        target_type="screening",
        target_id=str(row.id),
        before={"resolution": "open"},
        after={"resolution": resolution, "subject_type": row.subject_type},
        reason=note,
        request=request,
    )
    # Baseline 5.4: a confirmed sanctions or PEP match on the customer
    # themself raises their risk rating to high (Task 8).
    if (
        resolution == "confirmed"
        and row.subject_type == "user"
        and row.user_id is not None
        and any(
            isinstance(m, dict) and m.get("list_type") in ("sanctions", "pep")
            for m in row.matches or []
        )
    ):
        from app.services.aml import risk_rating  # noqa: PLC0415

        risk_rating.raise_to_high(
            db,
            user_id=row.user_id,
            source="screening",
            reason="Confirmed sanctions or PEP screening match",
            actor=actor,
            screening_result_id=row.id,
            request=request,
        )
    return row
