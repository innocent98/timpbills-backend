"""Admin flags, notes and the user timeline (AML plan Task 6b, section 4.2).

* ``POST /admin/transactions/{reference}/flag`` (``payments.hold``): mark a
  transaction for attention, or clear an active flag of a type. Flags show on
  the transaction list (``flagged`` filter) and detail.
* ``POST /admin/notes`` / ``GET /admin/notes``: internal, append-only notes on
  a user, transaction, transfer report or case. The route needs ``tx.view``;
  each target type also needs the permission that lets the role see that
  target (user: ``users.view``, report: ``reports.view``, case: ``aml.work``).
* ``GET /admin/users/{user_id}/timeline`` (``users.view``): one ordered list of
  what happened to a user. AML alerts are listed only for ``aml.work``.

Nothing here is customer-visible.
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import get_db, require_admin, require_admin_csrf, require_permission
from app.db.models.admin_note import NOTE_TARGET_TYPES, AdminNote
from app.db.models.admin_user import AdminUser
from app.db.models.aml_alert import AmlAlert
from app.db.models.kyc_record import KycRecord
from app.db.models.transaction import Transaction
from app.db.models.transaction_flag import FLAG_TYPES, TransactionFlag
from app.db.models.transaction_hold import PaymentReview, TransactionHold
from app.db.models.transfer_report import TransferReport
from app.db.models.user import User
from app.db.models.user_access_event import UserAccessEvent
from app.db.models.user_device import UserDevice
from app.db.models.wallet_hold import WalletHold
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_permissions import has_permission
from app.services.admin_service import flag_dict
from app.services.payment_hold_service import payment_hold_dict, review_dict
from app.services.wallet_hold_service import hold_dict
from app.utils.responses import success

router = APIRouter(prefix="/admin", tags=["admin-tx-controls"])

_WRITE_DEPS = [Depends(require_admin), Depends(require_admin_csrf)]
NOTE_BODY_MAX = 4000
TIMELINE_MAX = 200

# The permission a role needs to see (and so to annotate) each target type.
_TARGET_PERMISSION = {
    "user": "users.view",
    "transaction": "tx.view",
    "report": "reports.view",
    "case": "aml.work",
}


def _rid(request: Request):
    return getattr(request.state, "request_id", None)


def _err(status: int, code: str, message: str, details: dict | None = None) -> HTTPException:
    detail: dict = {"code": code, "message": message}
    if details:
        detail["details"] = details
    return HTTPException(status_code=status, detail=detail)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat()


def note_dict(n: AdminNote) -> dict:
    return {
        "id": str(n.id),
        "target_type": n.target_type,
        "target_id": n.target_id,
        "author_id": str(n.author_id),
        "body": n.body,
        "created_at": _iso(n.created_at),
    }


# ── flags ─────────────────────────────────────────────────────────────────


class FlagRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    flag_type: Literal["suspicious", "review", "customer_dispute", "other"]
    reason: str = Field(min_length=3, max_length=1000)
    clear: bool = False


@router.post("/transactions/{reference}/flag", response_model=None, dependencies=_WRITE_DEPS)
async def flag_transaction(
    reference: str,
    body: FlagRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("payments.hold"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Set a flag (one active flag per type), or with ``clear: true`` clear the
    active flag of that type. Returns the transaction's flags."""
    tx = db.query(Transaction).filter(Transaction.reference == reference[:64]).first()
    if tx is None:
        raise _err(404, "TRANSACTION_NOT_FOUND", "Transaction not found")
    active = (
        db.query(TransactionFlag)
        .filter(
            TransactionFlag.transaction_id == tx.id,
            TransactionFlag.flag_type == body.flag_type,
            TransactionFlag.cleared_at.is_(None),
        )
        .with_for_update()
        .first()
    )
    now = datetime.now(UTC)
    if body.clear:
        if active is None:
            raise _err(409, "FLAG_NOT_ACTIVE", "This transaction has no active flag of that type.")
        active.cleared_at, active.cleared_by, active.clear_reason = now, admin.id, body.reason
        action, after = "tx.unflag", {"flag_id": str(active.id), "flag_type": body.flag_type}
    else:
        if active is not None:
            raise _err(
                409, "FLAG_ALREADY_ACTIVE", "This flag is already set.", {"flag_id": str(active.id)}
            )
        active = TransactionFlag(
            transaction_id=tx.id,
            flag_type=body.flag_type,
            reason=body.reason,
            set_by=admin.id,
            created_at=now,
        )
        db.add(active)
        db.flush()
        action, after = "tx.flag", {"flag_id": str(active.id), "flag_type": body.flag_type}
    AdminAuditService.record(
        db,
        actor=admin,
        action=action,
        target_type="transaction",
        target_id=tx.reference,
        after=after,
        reason=body.reason,
        request=request,
    )
    db.commit()
    flags = (
        db.query(TransactionFlag)
        .filter(TransactionFlag.transaction_id == tx.id)
        .order_by(TransactionFlag.created_at.desc())
        .all()
    )
    return success(
        {"reference": tx.reference, "flags": [flag_dict(f) for f in flags]},
        request_id=_rid(request),
    )


# ── notes ─────────────────────────────────────────────────────────────────


class NoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_type: Literal["user", "transaction", "report", "case"]
    target_id: str = Field(min_length=1, max_length=64)
    body: str = Field(min_length=1, max_length=NOTE_BODY_MAX)


def _check_target(db: Session, admin: AdminUser, target_type: str, target_id: str) -> str:
    """Permission for the target type, then the target must exist. Returns the
    canonical id (uuid string, or the transaction reference)."""
    perm = _TARGET_PERMISSION[target_type]
    if not has_permission(admin.role, perm):
        raise _err(
            403, "ADMIN_FORBIDDEN", "Your role does not allow this action", {"permission": perm}
        )
    if target_type == "transaction":
        if db.query(Transaction.id).filter(Transaction.reference == target_id).first() is None:
            raise _err(404, "TARGET_NOT_FOUND", "Note target not found")
        return target_id
    try:
        uid = UUID(target_id)
    except ValueError:
        raise _err(404, "TARGET_NOT_FOUND", "Note target not found") from None
    from app.db.models.aml_case import AmlCase  # noqa: PLC0415

    model = {"user": User, "report": TransferReport, "case": AmlCase}.get(target_type)
    if model is not None and db.query(model.id).filter(model.id == uid).first() is None:
        raise _err(404, "TARGET_NOT_FOUND", "Note target not found")
    return str(uid)


@router.post("/notes", response_model=None, status_code=201, dependencies=_WRITE_DEPS)
async def add_note(
    body: NoteRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("tx.view"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Append an internal note. Notes cannot be edited or deleted."""
    text = body.body.strip()
    if not text:
        raise _err(422, "NOTE_EMPTY", "Write a note.")
    target_id = _check_target(db, admin, body.target_type, body.target_id)
    if body.target_type == "case":
        # A case note also goes on the case timeline and audits as case.note.
        from app.services.aml.case_service import CaseService  # noqa: PLC0415

        note = CaseService.add_note(
            db, actor=admin, case_id=target_id, body=text, request=request
        )
        db.commit()
        return success(note_dict(note), request_id=_rid(request))
    note = AdminNote(
        target_type=body.target_type,
        target_id=target_id,
        author_id=admin.id,
        body=text,
        created_at=datetime.now(UTC),
    )
    db.add(note)
    db.flush()
    AdminAuditService.record(
        db,
        actor=admin,
        action="note.add",
        target_type=body.target_type,
        target_id=target_id,
        after={"note_id": str(note.id)},
        request=request,
    )
    db.commit()
    return success(note_dict(note), request_id=_rid(request))


@router.get("/notes", response_model=None)
async def list_notes(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("tx.view"))],
    db: Annotated[Session, Depends(get_db)],
    target_type: Literal["user", "transaction", "report", "case"] = Query(...),
    target_id: str = Query(..., min_length=1, max_length=64),
    limit: int = Query(default=50, ge=1, le=200),
):
    target_id = _check_target(db, admin, target_type, target_id)
    rows = (
        db.query(AdminNote)
        .filter(AdminNote.target_type == target_type, AdminNote.target_id == target_id)
        .order_by(AdminNote.created_at.desc())
        .limit(limit)
        .all()
    )
    return success({"items": [note_dict(n) for n in rows]}, request_id=_rid(request))


# ── timeline ──────────────────────────────────────────────────────────────


def _amount(v) -> str:
    return str(Decimal(v).quantize(Decimal("0.01")))


@router.get("/users/{user_id}/timeline", response_model=None)
async def user_timeline(
    user_id: str,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("users.view"))],
    db: Annotated[Session, Depends(get_db)],
    limit: int = Query(default=100, ge=1, le=TIMELINE_MAX),
):
    """Newest first: transactions, access changes, payment holds and reviews,
    wallet holds, AML alerts, notes, transfer reports, KYC attempts and new devices. Each
    item has ``at``, ``kind`` and a small body; no account numbers, BVN or
    contact details. Holds and reviews show only to roles that may act on them."""
    try:
        uid = UUID(user_id)
    except ValueError:
        raise _err(404, "USER_NOT_FOUND", "User not found") from None
    if db.query(User.id).filter(User.id == uid).first() is None:
        raise _err(404, "USER_NOT_FOUND", "User not found")
    now = datetime.now(UTC)
    items: list[dict] = []

    for t in (
        db.query(Transaction)
        .filter(Transaction.user_id == uid)
        .order_by(Transaction.created_at.desc())
        .limit(limit)
    ):
        items.append(
            {
                "at": _iso(t.created_at),
                "kind": "transaction",
                "reference": t.reference,
                "type": t.type.value,
                "status": t.status.value,
                "amount": _amount(t.amount),
            }
        )
    for e in (
        db.query(UserAccessEvent)
        .filter(UserAccessEvent.user_id == uid)
        .order_by(UserAccessEvent.created_at.desc())
        .limit(limit)
    ):
        item = {
            "at": _iso(e.created_at),
            "kind": "access_change",
            "from_state": e.from_state.value,
            "to_state": e.to_state.value,
        }
        if has_permission(admin.role, "users.restrict"):
            item["reason_code"] = e.reason_code
        items.append(item)
    if has_permission(admin.role, "payments.hold"):
        for h in (
            db.query(TransactionHold)
            .filter(TransactionHold.user_id == uid)
            .order_by(TransactionHold.created_at.desc())
            .limit(limit)
        ):
            d = payment_hold_dict(h, now=now)
            items.append(
                {
                    "at": d["created_at"],
                    "kind": "payment_hold",
                    "reference": d["reference"],
                    "rail": d["rail"],
                    "amount": d["amount"],
                    "status": d["status"],
                    "source": d["source"],
                }
            )
        for r in (
            db.query(PaymentReview)
            .filter(PaymentReview.user_id == uid)
            .order_by(PaymentReview.created_at.desc())
            .limit(limit)
        ):
            d = review_dict(r, now=now)
            items.append(
                {
                    "at": d["created_at"],
                    "kind": "payment_review",
                    "id": d["id"],
                    "min_amount": d["min_amount"],
                    "status": d["status"],
                    "reason_code": d["reason_code"],
                }
            )
    if has_permission(admin.role, "funds.hold"):
        for w in (
            db.query(WalletHold)
            .filter(WalletHold.user_id == uid)
            .order_by(WalletHold.created_at.desc())
            .limit(limit)
        ):
            d = hold_dict(w, now=now)
            items.append(
                {
                    "at": d["created_at"],
                    "kind": "wallet_hold",
                    "id": d["id"],
                    "amount": d["amount"],
                    "status": d["status"],
                    "reason_code": d["reason_code"],
                }
            )
    if has_permission(admin.role, "aml.work"):
        for a in (
            db.query(AmlAlert)
            .filter(AmlAlert.user_id == uid)
            .order_by(AmlAlert.created_at.desc())
            .limit(limit)
        ):
            items.append(
                {
                    "at": _iso(a.created_at),
                    "kind": "aml_alert",
                    "id": str(a.id),
                    "rule_code": a.rule_code,
                    "severity": a.severity,
                    "status": a.status,
                    "shadow": bool(a.shadow),
                }
            )
    for n in (
        db.query(AdminNote)
        .filter(AdminNote.target_type == "user", AdminNote.target_id == str(uid))
        .order_by(AdminNote.created_at.desc())
        .limit(limit)
    ):
        items.append(
            {
                "at": _iso(n.created_at),
                "kind": "note",
                "id": str(n.id),
                "author_id": str(n.author_id),
                "body": n.body,
            }
        )
    if has_permission(admin.role, "reports.view"):
        for rep in (
            db.query(TransferReport)
            .filter(TransferReport.reporter_user_id == uid)
            .order_by(TransferReport.created_at.desc())
            .limit(limit)
        ):
            items.append(
                {
                    "at": _iso(rep.created_at),
                    "kind": "transfer_report",
                    "id": str(rep.id),
                    "reason": rep.reason.value,
                    "status": rep.status.value if hasattr(rep.status, "value") else rep.status,
                }
            )
    for k in (
        db.query(KycRecord)
        .filter(KycRecord.user_id == uid)
        .order_by(KycRecord.created_at.desc())
        .limit(limit)
    ):
        items.append(
            {
                "at": _iso(k.created_at),
                "kind": "kyc_attempt",
                "verification_type": k.verification_type,
                "status": k.status,
                "tier_before": k.tier_before,
                "tier_after": k.tier_after,
            }
        )
    for dev in (
        db.query(UserDevice)
        .filter(UserDevice.user_id == uid)
        .order_by(UserDevice.first_seen_at.desc())
        .limit(limit)
    ):
        items.append(
            {
                "at": _iso(dev.first_seen_at),
                "kind": "new_device",
                "device_id": dev.device_id,
                "app_platform": dev.app_platform,
                "app_build": dev.app_build,
            }
        )

    items.sort(key=lambda i: i["at"] or "", reverse=True)
    return success({"user_id": str(uid), "items": items[:limit]}, request_id=_rid(request))


__all__ = ["router", "FLAG_TYPES", "NOTE_TARGET_TYPES"]
