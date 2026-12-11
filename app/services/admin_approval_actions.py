"""What each approvable action type validates, shows and executes.

``AdminApprovalService`` is generic; this module is the registry
(``ACTIONS``). An executor runs inside the approval's transaction, with the
APPROVER as the acting admin, and raises ``AdminApprovalError`` (or the HTTP
errors of the code it reuses) when the action can no longer be carried out; the
approval then stays pending.
"""
from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminRole, AdminUser
from app.services.admin_approval_service import (
    ActionSpec,
    AdminApprovalError,
    ExecContext,
)
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_manage_errors import wrap_management_errors
from app.services.admin_management_service import AdminManagementService
from app.services.admin_manual_refund_service import check_refundable, execute_manual_refund
from app.services.admin_permissions import holds_approve_permission
from app.services.admin_totp_service import AdminTotpService
from app.services.app_setting_admin_service import (
    EDITABLE_SETTINGS,
    AppSettingAdminService,
    SettingError,
)


def _only(payload: dict, keys: set[str]) -> None:
    if set(payload) != keys:
        raise AdminApprovalError(
            "APPROVAL_PAYLOAD_INVALID", 422, f"Payload must have exactly: {', '.join(sorted(keys))}."
        )


def _admin(db: Session, raw: Any) -> AdminUser:
    try:
        admin_id = UUID(str(raw))
    except ValueError:
        raise AdminApprovalError("APPROVAL_PAYLOAD_INVALID", 422, "admin_id is not valid.") from None
    admin = db.get(AdminUser, admin_id)
    if admin is None:
        raise AdminApprovalError("ADMIN_NOT_FOUND", 404, "Admin not found")
    return admin


# ----- setting.change --------------------------------------------------------
def _setting_spec(payload: dict):
    spec = EDITABLE_SETTINGS.get(payload.get("key"))
    if spec is None:
        raise AdminApprovalError("SETTING_UNKNOWN", 404, "That setting does not exist.")
    return spec


def _setting_validate(db: Session, payload: dict, actor: AdminUser) -> dict:
    _only(payload, {"key", "value"})
    _setting_spec(payload)
    try:
        value = AppSettingAdminService.validate(db, payload["key"], payload["value"])
    except SettingError as exc:
        raise AdminApprovalError(exc.code, exc.status, exc.message, exc.details) from None
    if value == AppSettingAdminService.current(db, payload["key"]):
        raise AdminApprovalError("SETTING_UNCHANGED", 409, "That is already the current value.")
    return {"key": payload["key"], "value": value}


def _setting_execute(db: Session, approval: AdminApproval, approver: AdminUser, ctx: ExecContext) -> None:
    try:
        AppSettingAdminService.apply(
            db, actor=approver, key=approval.payload["key"], value=approval.payload["value"],
            reason=approval.reason, approval_id=approval.id, request=ctx.request,
        )
    except SettingError as exc:
        raise AdminApprovalError(exc.code, exc.status, exc.message, exc.details) from None


# ----- refund.large ----------------------------------------------------------
def _refund_validate(db: Session, payload: dict, actor: AdminUser) -> dict:
    _only(payload, {"reference", "reason", "allow_non_failed", "amount"})
    return {
        "reference": str(payload["reference"]), "reason": str(payload["reason"]),
        "allow_non_failed": bool(payload["allow_non_failed"]), "amount": str(payload["amount"]),
    }


def _refund_execute(db: Session, approval: AdminApproval, approver: AdminUser, ctx: ExecContext) -> None:
    p = approval.payload
    if ctx.bill_svc is None:
        raise AdminApprovalError("APPROVAL_CONTEXT_MISSING", 500, "Refund service unavailable.")
    # The same guards as the direct endpoint, run again now: a lot can change in a
    # day (a webhook refund, a status change).
    tx = check_refundable(
        db, reference=p["reference"], reason=p["reason"], allow_non_failed=p["allow_non_failed"]
    )
    if str(tx.amount) != p["amount"]:
        raise AdminApprovalError(
            "APPROVAL_STALE", 409, "The transaction amount changed since the request. Ask again."
        )
    execute_manual_refund(
        db, admin=approver, tx=tx, reason=p["reason"], request=ctx.request,
        bill_svc=ctx.bill_svc, approval_id=approval.id,
    )


# ----- admin.role_change -----------------------------------------------------
def _role_validate(db: Session, payload: dict, actor: AdminUser) -> dict:
    _only(payload, {"admin_id", "role"})
    target = _admin(db, payload["admin_id"])
    try:
        role = AdminRole(payload["role"])
    except ValueError:
        raise AdminApprovalError("APPROVAL_PAYLOAD_INVALID", 422, "Unknown role.") from None
    if target.id == actor.id:
        raise AdminApprovalError("CANNOT_MODIFY_SELF", 409, "You cannot change your own role or access.")
    if target.role is role:
        raise AdminApprovalError("ROLE_UNCHANGED", 409, "That admin already has this role.")
    return {
        "admin_id": str(target.id), "email": target.email,
        "from_role": target.role.value, "role": role.value,
    }


def _role_execute(db: Session, approval: AdminApproval, approver: AdminUser, ctx: ExecContext) -> None:
    p = approval.payload
    target = _admin(db, p["admin_id"])
    if target.role.value != p["from_role"]:
        raise AdminApprovalError(
            "APPROVAL_STALE", 409, "That admin's role changed since the request. Ask again."
        )
    with wrap_management_errors():
        AdminManagementService(db).update(
            actor=approver, admin_id=target.id, role=AdminRole(p["role"]), is_active=None,
            reason=approval.reason, request=ctx.request, approved=True,
            approval_id=approval.id,
        )


# ----- admin.create_privileged (a role that can approve: super admin, finance, compliance)
def _super_validate(db: Session, payload: dict, actor: AdminUser) -> dict:
    _only(payload, {"email", "full_name", "role", "password_hash"})
    try:
        role = AdminRole(payload["role"])
    except ValueError:
        raise AdminApprovalError("APPROVAL_PAYLOAD_INVALID", 422, "Unknown role.") from None
    if not holds_approve_permission(role):
        raise AdminApprovalError(
            "APPROVAL_PAYLOAD_INVALID", 422, "Only a role that can approve requests needs this."
        )
    email = str(payload["email"]).strip().lower()
    if db.query(AdminUser).filter(func.lower(AdminUser.email) == email).first() is not None:
        raise AdminApprovalError("ADMIN_EMAIL_IN_USE", 409, "An admin with that email already exists.")
    # One pending create per email, whatever its name or role: a second one could
    # only fail at approval (the email would be taken by then).
    pending = db.query(AdminApproval.payload).filter(
        AdminApproval.action_type == "admin.create_privileged", AdminApproval.status == "pending"
    )
    if any(str((p or {}).get("email", "")).lower() == email for (p,) in pending):
        raise AdminApprovalError(
            "APPROVAL_ALREADY_PENDING", 409, "The same request is already waiting for approval."
        )
    return {"email": email, "full_name": str(payload["full_name"]).strip(),
            "role": payload["role"], "password_hash": str(payload["password_hash"])}


def _super_execute(db: Session, approval: AdminApproval, approver: AdminUser, ctx: ExecContext) -> None:
    p = approval.payload
    with wrap_management_errors():
        AdminManagementService(db).create(
            actor=approver, email=p["email"], full_name=p["full_name"], role=AdminRole(p["role"]),
            password_hash=p["password_hash"], approved=True, approval_id=approval.id,
            request=ctx.request,
        )


# ----- admin.reset_2fa -------------------------------------------------------
def _reset_validate(db: Session, payload: dict, actor: AdminUser) -> dict:
    _only(payload, {"admin_id"})
    target = _admin(db, payload["admin_id"])
    return {"admin_id": str(target.id), "email": target.email}


def _reset_execute(db: Session, approval: AdminApproval, approver: AdminUser, ctx: ExecContext) -> None:
    target = _admin(db, approval.payload["admin_id"])
    AdminTotpService(db).reset(target)
    AdminAuditService.record(
        db, actor=approver, action="admin.2fa_reset", target_type="admin", target_id=str(target.id),
        after={"factor": "off"}, reason=approval.reason, approval_id=approval.id, request=ctx.request,
    )


# ----- user.reactivate / user.close (AML Task 5a) ----------------------------
def _user_action(action: str):
    from app.services.user_access_service import (  # noqa: PLC0415
        UserAccessError,
        UserAccessService,
    )

    def _as_approval_error(exc: UserAccessError) -> AdminApprovalError:
        return AdminApprovalError(exc.code, exc.status, exc.message, exc.details)

    def validate(db: Session, payload: dict, actor: AdminUser) -> dict:
        try:
            return UserAccessService.validate_payload(db, payload, action)
        except UserAccessError as exc:
            raise _as_approval_error(exc) from None

    def execute(db: Session, approval: AdminApproval, approver: AdminUser, ctx: ExecContext) -> None:
        try:
            UserAccessService.execute_approved(
                db, approval=approval, approver=approver, action=action,
                request=ctx.request, after_commit=ctx.after_commit,
            )
        except UserAccessError as exc:
            raise _as_approval_error(exc) from None

    return validate, execute


_reactivate_validate, _reactivate_execute = _user_action("reactivate")
_close_validate, _close_execute = _user_action("close")


# ----- card.unfund (virtual cards Task C8) ------------------------------------
def _card_unfund_validate(db: Session, payload: dict, actor: AdminUser) -> dict:
    from app.services.card_admin_service import validate_unfund  # noqa: PLC0415

    return validate_unfund(db, payload, actor)


def _card_unfund_execute(
    db: Session, approval: AdminApproval, approver: AdminUser, ctx: ExecContext
) -> None:
    from app.services.card_admin_service import execute_unfund  # noqa: PLC0415

    execute_unfund(db, approval, approver, ctx)


def _p(permission: str):
    return lambda payload: permission


ACTIONS: dict[str, ActionSpec] = {
    "setting.change": ActionSpec(
        request_permission=lambda payload: _setting_spec(payload).request_permission,
        approve_permission=lambda payload: _setting_spec(payload).approve_permission,
        validate=_setting_validate, execute=_setting_execute,
        summarize=lambda p: {"setting": p["key"], "new_value": p["value"]},
        target=lambda p: ("setting", p["key"]),
    ),
    "refund.large": ActionSpec(
        request_permission=_p("refund.large.request"), approve_permission=_p("refund.large.approve"),
        validate=_refund_validate, execute=_refund_execute,
        summarize=lambda p: {"reference": p["reference"], "amount": p["amount"],
                             "allow_non_failed": p["allow_non_failed"]},
        target=lambda p: ("transaction", p["reference"]),
    ),
    "admin.role_change": ActionSpec(
        request_permission=_p("admins.manage"), approve_permission=_p("admins.approve"),
        validate=_role_validate, execute=_role_execute,
        summarize=lambda p: {"admin": p["email"], "from_role": p["from_role"], "to_role": p["role"]},
        target=lambda p: ("admin", p["admin_id"]),
        subject_admin=lambda p: p["admin_id"],
    ),
    "admin.create_privileged": ActionSpec(
        request_permission=_p("admins.manage"), approve_permission=_p("admins.approve"),
        validate=_super_validate, execute=_super_execute,
        summarize=lambda p: {"email": p["email"], "full_name": p["full_name"], "role": p["role"]},
        target=lambda p: ("admin", p["email"]),
        # Salted per call: hashing it made every repeat look new (APPROVAL_ALREADY_PENDING
        # never fired). The hash still covers email, name and role.
        unhashed_fields=frozenset({"password_hash"}),
    ),
    "user.reactivate": ActionSpec(
        request_permission=_p("users.reactivate.request"),
        approve_permission=_p("users.reactivate.approve"),
        validate=_reactivate_validate, execute=_reactivate_execute,
        summarize=lambda p: {"user_id": p["user_id"], "from_state": p["from_state"],
                             "to_state": "active", "reason_code": p["reason_code"]},
        target=lambda p: ("user", p["user_id"]),
        view_permission="users.restrict",
        allow_break_glass=False,
    ),
    "user.close": ActionSpec(
        request_permission=_p("users.reactivate.request"),
        approve_permission=_p("users.reactivate.approve"),
        validate=_close_validate, execute=_close_execute,
        summarize=lambda p: {"user_id": p["user_id"], "from_state": p["from_state"],
                             "to_state": "closed", "reason_code": p["reason_code"],
                             "close_reason": p.get("close_reason")},
        target=lambda p: ("user", p["user_id"]),
        view_permission="users.restrict",
        allow_break_glass=False,
    ),
    # Empty a card held for compliance (C15): the money goes back to the user's
    # balance. Two people always (no break glass); the reason is need to know.
    "card.unfund": ActionSpec(
        request_permission=_p("funds.hold"), approve_permission=_p("funds.hold"),
        validate=_card_unfund_validate, execute=_card_unfund_execute,
        summarize=lambda p: {"card_id": p["card_id"], "user_id": p["user_id"]},
        target=lambda p: ("card", p["card_id"]),
        view_permission="cards.freeze",
        allow_break_glass=False,
    ),
    "admin.reset_2fa": ActionSpec(
        request_permission=_p("admins.manage"), approve_permission=_p("admins.approve"),
        validate=_reset_validate, execute=_reset_execute,
        summarize=lambda p: {"admin": p["email"]},
        target=lambda p: ("admin", p["admin_id"]),
        subject_admin=lambda p: p["admin_id"],
    ),
}

# Action types a console user may request through ``POST /admin/approvals``. The
# others are created by the endpoint that owns them (a refund, a new super admin).
DIRECT_ACTIONS: frozenset[str] = frozenset({"setting.change", "admin.role_change", "admin.reset_2fa"})
