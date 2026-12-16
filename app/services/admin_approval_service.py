"""Two-person approval (maker-checker, AML plan 4.8 and N8).

Flow: a maker ``request``s an action (frozen payload, 24 h expiry); a different
admin who holds that action's approve permission ``approve``s it and the server
executes it, once, in the same transaction as the approval. Rules enforced here:

* the requester cannot approve their own request, except through break-glass
  (N2: super admin only, written reason, flagged ``self_approved`` and audited as
  ``approval.break_glass``, switchable off in settings);
* the approver must hold the approve permission of THAT action;
* the payload is frozen: a stored hash is re-checked at approval, and an identical
  request cannot be pending twice (a changed payload is a new request);
* an expired request cannot be approved; an approved request cannot be approved
  again (the row is locked and its status checked);
* the approver cannot be the target admin of an admin action.

What each action type does lives in ``admin_approval_actions``.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminUser
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_permissions import has_permission

EXPIRY_HOURS = 24
BREAK_GLASS_REASON_MIN = 20
BREAK_GLASS_KEY = "maker_checker_break_glass_enabled"


class AdminApprovalError(Exception):
    def __init__(self, code: str, status: int, message: str, details: dict | None = None) -> None:
        super().__init__(code)
        self.code, self.status, self.message, self.details = code, status, message, details


@dataclass
class ExecContext:
    """What an executor may need beyond the database."""

    request: Any = None
    bill_svc: Any = None
    # Side effects that must not run unless the approval commits (customer
    # notifications). Run in order after the commit; a failure is logged only.
    after_commit: list = field(default_factory=list)
    # Forced reversal (AML Task 9): the money service, whose money lock the
    # caller holds, and what the caller must send once the approval commits.
    money: Any = None
    money_lock_user_id: Any = None
    pending_send: Any = None


@dataclass(frozen=True)
class ActionSpec:
    request_permission: Callable[[dict], str]
    approve_permission: Callable[[dict], str]
    validate: Callable[[Session, dict, AdminUser], dict]
    execute: Callable[[Session, AdminApproval, AdminUser, ExecContext], None]
    summarize: Callable[[dict], dict]
    target: Callable[[dict], tuple[str, str]]
    # The admin the action is about (the approver may not be them), if any.
    subject_admin: Callable[[dict], str | None] = lambda payload: None  # noqa: E731
    # Need to know: a viewer without this permission sees the request with its
    # summary and free text redacted (e.g. a user's access reason, AML Task 5a).
    view_permission: str | None = None
    # False where two people must always decide (lifting or closing a held
    # account, AML Task 5a): a superadmin cannot approve their own request.
    allow_break_glass: bool = True
    # Payload keys left out of ``payload_hash``: values that differ on every call
    # for the same intent (a freshly salted password hash). Without this, the
    # pending-duplicate guard never matches a repeated request.
    unhashed_fields: frozenset[str] = frozenset()
    # Optional hooks for a target that shows its own approval state (a broadcast
    # is "waiting for approval"). Both run inside the service's transaction.
    on_requested: Callable[[Session, AdminApproval], None] | None = None
    # Called when a request is refused, withdrawn or expires.
    on_closed: Callable[[Session, AdminApproval], None] | None = None


def _actions() -> dict[str, ActionSpec]:
    from app.services.admin_approval_actions import ACTIONS  # noqa: PLC0415 (avoids a cycle)

    return ACTIONS


def payload_hash(action_type: str, payload: dict, unhashed: frozenset[str] = frozenset()) -> str:
    hashed = {k: v for k, v in payload.items() if k not in unhashed}
    blob = json.dumps(
        {"action": action_type, "payload": hashed},
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def _forbidden(permission: str) -> AdminApprovalError:
    return AdminApprovalError(
        "ADMIN_FORBIDDEN", 403, "Your role does not allow this action", {"permission": permission}
    )


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class AdminApprovalService:
    # ----- request ---------------------------------------------------------
    @classmethod
    def request(
        cls, db: Session, *, actor: AdminUser, action_type: str, payload: dict, reason: str,
        request: Any = None, now: datetime | None = None,
    ) -> AdminApproval:
        spec = _actions().get(action_type)
        if spec is None:
            raise AdminApprovalError("APPROVAL_UNKNOWN_ACTION", 422, "Unknown action type.")
        reason = (reason or "").strip()
        if len(reason) < 3:
            raise AdminApprovalError("REASON_REQUIRED", 422, "A reason of at least 3 characters is required.")
        needed = spec.request_permission(payload)
        if not has_permission(actor.role, needed):
            raise _forbidden(needed)
        clean = spec.validate(db, payload, actor)
        now = now or datetime.now(UTC)
        approval = AdminApproval(
            action_type=action_type, payload=clean,
            payload_hash=payload_hash(action_type, clean, spec.unhashed_fields),
            status="pending", requested_by=actor.id, requested_at=now,
            expires_at=now + timedelta(hours=EXPIRY_HOURS), reason=reason,
        )
        try:
            with db.begin_nested():
                db.add(approval)
                db.flush()
        except IntegrityError:
            raise AdminApprovalError(
                "APPROVAL_ALREADY_PENDING", 409,
                "The same request is already waiting for approval.",
            ) from None
        try:
            if spec.on_requested is not None:
                spec.on_requested(db, approval)
            target_type, target_id = spec.target(clean)
            AdminAuditService.record(
                db, actor=actor, action="approval.requested", target_type=target_type,
                target_id=target_id, after={"action_type": action_type, "summary": spec.summarize(clean)},
                reason=reason, approval_id=approval.id, request=request,
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
        return approval

    # ----- approve ---------------------------------------------------------
    @classmethod
    def approve(
        cls, db: Session, *, approver: AdminUser, approval_id: UUID, reason: str | None = None,
        break_glass: bool = False, ctx: ExecContext | None = None, now: datetime | None = None,
    ) -> AdminApproval:
        ctx = ctx or ExecContext()
        now = now or datetime.now(UTC)
        try:
            approval = cls._locked(db, approval_id)
            spec = _actions()[approval.action_type]
            if approval.status != "pending":
                raise AdminApprovalError(
                    "APPROVAL_NOT_PENDING", 409, f"This request is already {approval.status}.",
                    {"status": approval.status},
                )
            if now >= _aware(approval.expires_at):
                cls._expire_one(db, approval, now)
                db.commit()
                raise AdminApprovalError("APPROVAL_EXPIRED", 409, "This request has expired. Ask again.")
            if approval.payload_hash not in (
                payload_hash(approval.action_type, approval.payload, spec.unhashed_fields),
                # Rows asked before ``unhashed_fields`` existed hashed every field
                # (a stricter check), so they stay approvable after deploy.
                payload_hash(approval.action_type, approval.payload),
            ):
                raise AdminApprovalError(
                    "APPROVAL_PAYLOAD_CHANGED", 409,
                    "This request was altered after it was made. Ask again.",
                )
            needed = spec.approve_permission(approval.payload)
            if not has_permission(approver.role, needed):
                raise _forbidden(needed)
            if spec.subject_admin(approval.payload) == str(approver.id):
                raise AdminApprovalError(
                    "APPROVER_IS_TARGET", 403, "You cannot approve a change to your own account."
                )
            requester = db.get(AdminUser, approval.requested_by)
            if (
                requester is None
                or not requester.is_active
                or not has_permission(requester.role, spec.request_permission(approval.payload))
            ):
                raise AdminApprovalError(
                    "APPROVAL_REQUESTER_INVALID", 409,
                    "The person who made this request is no longer allowed to make it. Ask again.",
                )
            own = approval.requested_by == approver.id
            if own and not break_glass:
                raise AdminApprovalError(
                    "APPROVAL_SELF_APPROVE", 403, "A different admin must approve your request."
                )
            if break_glass and not own:
                raise AdminApprovalError(
                    "BREAK_GLASS_NOT_NEEDED", 409,
                    "Break-glass is only for approving your own request.",
                )
            if break_glass and not spec.allow_break_glass:
                raise AdminApprovalError(
                    "BREAK_GLASS_NOT_ALLOWED", 403,
                    "This request always needs a different admin to approve it.",
                )
            if break_glass:
                cls._check_break_glass(db, approver, reason)
            approval.status = "approved"
            approval.decided_by, approval.decided_at = approver.id, now
            approval.decision_reason = (reason or "").strip() or None
            approval.self_approved = bool(break_glass)
            target_type, target_id = spec.target(approval.payload)
            AdminAuditService.record(
                db, actor=approver,
                action="approval.break_glass" if break_glass else "approval.approved",
                target_type=target_type, target_id=target_id,
                before={"status": "pending"},
                after={"status": "approved", "self_approved": bool(break_glass),
                       "action_type": approval.action_type,
                       "requested_by": str(approval.requested_by)},
                reason=approval.decision_reason, approval_id=approval.id, request=ctx.request,
            )
            # Mark it executed BEFORE the executor runs, in the same transaction: some
            # executors commit internally, and that single commit must carry the
            # state too. If the executor raises, the rollback below puts the
            # request back to pending, so a row can never be stranded as "approved".
            approval.status = "executed"
            approval.executed_at = now
            db.flush()
            spec.execute(db, approval, approver, ctx)
            db.commit()
        except AdminApprovalError:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise
        for hook in ctx.after_commit:
            try:
                hook()
            except Exception as exc:  # noqa: BLE001 - the approval already committed
                log.warning("approval after-commit hook failed err=%s", type(exc).__name__)
        db.refresh(approval)
        return approval

    @staticmethod
    def _check_break_glass(db: Session, approver: AdminUser, reason: str | None) -> None:
        from app.services.app_setting_service import AppSettingService  # noqa: PLC0415

        if not has_permission(approver.role, "approvals.break_glass"):
            raise _forbidden("approvals.break_glass")
        if not AppSettingService(db=db, ttl_seconds=0).get_bool(BREAK_GLASS_KEY, default=True):
            raise AdminApprovalError(
                "BREAK_GLASS_DISABLED", 403,
                "Self-approval is switched off. Ask a second approver.",
            )
        if len((reason or "").strip()) < BREAK_GLASS_REASON_MIN:
            raise AdminApprovalError(
                "BREAK_GLASS_REASON_REQUIRED", 422,
                f"Self-approval needs a written reason of at least {BREAK_GLASS_REASON_MIN} characters.",
            )

    # ----- reject ----------------------------------------------------------
    @classmethod
    def reject(
        cls, db: Session, *, actor: AdminUser, approval_id: UUID, reason: str,
        request: Any = None, now: datetime | None = None,
    ) -> AdminApproval:
        """The requester can withdraw their own request; anyone who could approve it
        can refuse it."""
        now = now or datetime.now(UTC)
        reason = (reason or "").strip()
        if len(reason) < 3:
            raise AdminApprovalError("REASON_REQUIRED", 422, "A reason of at least 3 characters is required.")
        try:
            approval = cls._locked(db, approval_id)
            spec = _actions()[approval.action_type]
            if approval.status != "pending":
                raise AdminApprovalError(
                    "APPROVAL_NOT_PENDING", 409, f"This request is already {approval.status}.",
                    {"status": approval.status},
                )
            if approval.requested_by != actor.id:
                needed = spec.approve_permission(approval.payload)
                if not has_permission(actor.role, needed):
                    raise _forbidden(needed)
            approval.status = "rejected"
            approval.decided_by, approval.decided_at, approval.decision_reason = actor.id, now, reason
            if spec.on_closed is not None:
                spec.on_closed(db, approval)
            target_type, target_id = spec.target(approval.payload)
            AdminAuditService.record(
                db, actor=actor, action="approval.rejected", target_type=target_type,
                target_id=target_id, before={"status": "pending"},
                after={"status": "rejected", "action_type": approval.action_type,
                       "withdrawn": approval.requested_by == actor.id},
                reason=reason, approval_id=approval.id, request=request,
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
        db.refresh(approval)
        return approval

    # ----- expiry ----------------------------------------------------------
    @classmethod
    def expire_stale(cls, db: Session, *, now: datetime | None = None) -> int:
        """Mark pending requests past their expiry as expired. Safe to run often."""
        now = now or datetime.now(UTC)
        rows = (
            db.query(AdminApproval)
            .filter(AdminApproval.status == "pending", AdminApproval.expires_at <= now)
            .with_for_update(skip_locked=True)
            .all()
        )
        try:
            for approval in rows:
                cls._expire_one(db, approval, now)
            db.commit()
        except Exception:
            db.rollback()
            raise
        return len(rows)

    @staticmethod
    def _expire_one(db: Session, approval: AdminApproval, now: datetime) -> None:
        spec = _actions()[approval.action_type]
        approval.status = "expired"
        approval.decided_at = now
        if spec.on_closed is not None:
            spec.on_closed(db, approval)
        target_type, target_id = spec.target(approval.payload)
        AdminAuditService.record(
            db, actor=None, action="approval.expired", target_type=target_type,
            target_id=target_id, before={"status": "pending"},
            after={"status": "expired", "action_type": approval.action_type},
            approval_id=approval.id,
        )

    # ----- read ------------------------------------------------------------
    @staticmethod
    def _locked(db: Session, approval_id: UUID) -> AdminApproval:
        approval = (
            db.query(AdminApproval)
            .filter(AdminApproval.id == approval_id)
            .with_for_update()
            # A caller may already have read the row: the check must see the
            # status as it is under the lock, not the identity map's copy.
            .populate_existing()
            .first()
        )
        if approval is None:
            raise AdminApprovalError("APPROVAL_NOT_FOUND", 404, "Approval request not found.")
        return approval

    @staticmethod
    def get(db: Session, approval_id: UUID) -> AdminApproval:
        approval = db.get(AdminApproval, approval_id)
        if approval is None:
            raise AdminApprovalError("APPROVAL_NOT_FOUND", 404, "Approval request not found.")
        return approval

    @staticmethod
    def list(
        db: Session, *, status: str | None = None, requested_by: UUID | None = None,
        self_approved: bool | None = None, limit: int = 50, offset: int = 0,
    ) -> tuple[list[AdminApproval], int]:
        q = db.query(AdminApproval)
        if status:
            q = q.filter(AdminApproval.status == status)
        if requested_by is not None:
            q = q.filter(AdminApproval.requested_by == requested_by)
        if self_approved is not None:
            q = q.filter(AdminApproval.self_approved.is_(self_approved))
        total = q.count()
        rows = q.order_by(AdminApproval.requested_at.desc(), AdminApproval.id).offset(offset).limit(limit).all()
        return rows, total

    @staticmethod
    def serialize(db: Session, approval: AdminApproval, viewer: AdminUser | None = None) -> dict:
        spec = _actions()[approval.action_type]
        ids = {i for i in (approval.requested_by, approval.decided_by) if i}
        people = {
            a.id: {"id": str(a.id), "email": a.email, "full_name": a.full_name}
            for a in db.query(AdminUser).filter(AdminUser.id.in_(ids)).all()
        } if ids else {}
        can_approve = can_reject = False
        if viewer is not None and approval.status == "pending":
            needed = spec.approve_permission(approval.payload)
            holds = has_permission(viewer.role, needed)
            subject = spec.subject_admin(approval.payload) == str(viewer.id)
            can_approve = holds and not subject and viewer.id != approval.requested_by
            can_reject = holds or viewer.id == approval.requested_by
        redacted = (
            spec.view_permission is not None
            and (viewer is None or not has_permission(viewer.role, spec.view_permission))
        )
        return {
            "id": str(approval.id),
            "action_type": approval.action_type,
            "summary": None if redacted else spec.summarize(approval.payload),
            "redacted": redacted,
            "status": approval.status,
            "reason": None if redacted else approval.reason,
            "requested_by": people.get(approval.requested_by),
            "requested_at": _aware(approval.requested_at).isoformat(),
            "expires_at": _aware(approval.expires_at).isoformat(),
            "decided_by": people.get(approval.decided_by) if approval.decided_by else None,
            "decided_at": _aware(approval.decided_at).isoformat() if approval.decided_at else None,
            "decision_reason": None if redacted else approval.decision_reason,
            "self_approved": bool(approval.self_approved),
            "executed_at": _aware(approval.executed_at).isoformat() if approval.executed_at else None,
            "you_can_approve": can_approve,
            "you_can_reject": can_reject,
        }
