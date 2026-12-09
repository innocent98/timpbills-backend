"""Create admins and change their role or active flag (AML plan 4.8).

Every change writes an audit row in the same commit. Rules: nobody changes their
own role or active flag (no privilege games, no accidental lockout), and the last
active super admin can never be demoted or deactivated. Role changes take effect
on the admin's next request (the role is read from this row, not the session).
Role changes and super-admin creation go through two-person approval
(``admin_approval_actions``); the executor passes ``approved=True``.
"""
from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security import hash_password
from app.db.models.admin_user import AdminRole, AdminUser
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_permissions import holds_approve_permission


class AdminManagementError(Exception):
    def __init__(self, code: str, status: int, message: str) -> None:
        super().__init__(code)
        self.code, self.status, self.message = code, status, message


class AdminManagementService:
    def __init__(self, db: Session) -> None:
        self._db = db

    def list(self) -> list[AdminUser]:
        return self._db.query(AdminUser).order_by(AdminUser.created_at, AdminUser.email).all()

    def create(
        self, *, actor: AdminUser, email: str, full_name: str, role: AdminRole,
        password: str | None = None, password_hash: str | None = None, approved: bool = False,
        approval_id: UUID | None = None, request: Any = None,
    ) -> AdminUser:
        """``approved=True`` is set only by the approval executor: it lets a super
        admin be created once a second person has approved. ``password_hash`` is
        used instead of ``password`` when the hash was frozen into an approval
        request (the clear password is never stored)."""
        email = email.strip().lower()
        if not approved:
            self._refuse_superadmin(role)
        if (password is None) == (password_hash is None):
            raise ValueError("pass exactly one of password and password_hash")
        if (
            self._db.query(AdminUser).filter(func.lower(AdminUser.email) == email).first()
            is not None
        ):
            raise AdminManagementError(
                "ADMIN_EMAIL_IN_USE", 409, "An admin with that email already exists."
            )
        admin = AdminUser(
            email=email, full_name=full_name.strip(), role=role,
            password_hash=password_hash or hash_password(password or ""), is_active=True,
        )
        try:
            self._db.add(admin)
            self._db.flush()
            AdminAuditService.record(
                self._db, actor=actor, action="admin.create", target_type="admin",
                target_id=str(admin.id),
                after={"email": admin.email, "full_name": admin.full_name,
                       "role": role.value, "is_active": True},
                approval_id=approval_id, request=request,
            )
            self._db.commit()
        except IntegrityError:
            # Two creates of the same email at once: the unique index picks one.
            self._db.rollback()
            raise AdminManagementError(
                "ADMIN_EMAIL_IN_USE", 409, "An admin with that email already exists."
            ) from None
        except Exception:
            self._db.rollback()
            raise
        self._db.refresh(admin)
        return admin

    @staticmethod
    def _refuse_superadmin(role: AdminRole | None) -> None:
        # No admin may mint an approver alone (a super admin, finance or compliance).
        # The approval executor passes ``approved=True`` once a second person agrees.
        if role is not None and holds_approve_permission(role):
            raise AdminManagementError(
                "SUPERADMIN_NEEDS_APPROVAL", 409,
                "Creating an admin who can approve requests needs a second person's approval.",
            )

    def update(
        self, *, actor: AdminUser, admin_id: UUID, role: AdminRole | None,
        is_active: bool | None, reason: str | None, request: Any = None,
        approved: bool = False, approval_id: UUID | None = None,
    ) -> AdminUser:
        if role is None and is_active is None:
            raise AdminManagementError("NO_FIELDS", 400, "No fields to update.")
        # Lock every active super admin first, in id order, then the target. Two
        # super admins demoting each other now queue up instead of both seeing
        # the other as "still there", and the fixed order rules out deadlocks.
        locked_supers = {
            row.id
            for row in self._db.query(AdminUser.id)
            .filter(AdminUser.role == AdminRole.superadmin, AdminUser.is_active.is_(True))
            .order_by(AdminUser.id)
            .with_for_update()
            .all()
        }
        target = (
            self._db.query(AdminUser).filter(AdminUser.id == admin_id).with_for_update().first()
        )
        if target is None:
            raise AdminManagementError("ADMIN_NOT_FOUND", 404, "Admin not found")
        if target.id == actor.id:
            raise AdminManagementError(
                "CANNOT_MODIFY_SELF", 409, "You cannot change your own role or access."
            )
        new_role = role if role is not None else target.role
        new_active = is_active if is_active is not None else bool(target.is_active)
        # Anything that would leave an active super admin who was not one before
        # (a promotion, or switching a deactivated super admin back on) needs a
        # second person; that arrives with the approvals flow.
        was_active_super = target.role is AdminRole.superadmin and bool(target.is_active)
        if new_role is AdminRole.superadmin and new_active and not was_active_super and not approved:
            self._refuse_superadmin(AdminRole.superadmin)
        loses_super = target.role is AdminRole.superadmin and target.is_active and (
            new_role is not AdminRole.superadmin or not new_active
        )
        if loses_super:
            others = (
                self._db.query(AdminUser)
                .filter(AdminUser.role == AdminRole.superadmin, AdminUser.is_active.is_(True),
                        AdminUser.id != target.id)
                .count()
            )
            if others == 0 or not (locked_supers - {target.id}):
                raise AdminManagementError(
                    "LAST_SUPERADMIN", 409, "There must always be one active super admin."
                )
        before: dict[str, Any] = {}
        after: dict[str, Any] = {}
        actions: list[str] = []
        if new_role is not target.role:
            before["role"], after["role"] = target.role.value, new_role.value
            target.role = new_role
            actions.append("admin.role_change")
        if new_active != bool(target.is_active):
            before["is_active"], after["is_active"] = bool(target.is_active), new_active
            target.is_active = new_active
            actions.append("admin.activate" if new_active else "admin.deactivate")
        try:
            # One audit row per kind of change, so the log filters cleanly.
            for action in actions:
                keys = ("role",) if action == "admin.role_change" else ("is_active",)
                AdminAuditService.record(
                    self._db, actor=actor, action=action, target_type="admin",
                    target_id=str(target.id),
                    before={k: before[k] for k in keys if k in before},
                    after={k: after[k] for k in keys if k in after},
                    reason=reason, approval_id=approval_id, request=request,
                )
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        self._db.refresh(target)
        return target
