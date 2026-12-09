"""Admin identity and admin management endpoints (AML plan Task 2).

``GET /admin/me`` tells the console who is signed in and what they may do (the
server stays the authority; the console only hides what it cannot do).
``/admin/admins`` lets a super admin create admins and change role or active
flag. Two-factor enrolment and step-up are in ``admin_2fa.py``.
"""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy.orm import Session

from app.api.deps import (
    get_admin_session_store,
    get_db,
    require_admin,
    require_admin_csrf,
    require_permission,
    require_step_up,
)
from app.core.security import hash_password
from app.db.models.admin_user import AdminRole, AdminUser
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.admin_management_service import AdminManagementError, AdminManagementService
from app.services.admin_permissions import PERMISSIONS, holds_approve_permission
from app.services.admin_session_store import AdminSessionStore
from app.services.admin_totp_service import AdminTotpService
from app.utils.responses import success

router = APIRouter(prefix="/admin", tags=["admin-security"])


def _admin_dict(a: AdminUser) -> dict:
    return {
        "id": str(a.id),
        "email": a.email,
        "full_name": a.full_name,
        "role": a.role.value,
        "is_active": bool(a.is_active),
        "last_login_at": a.last_login_at.isoformat() if a.last_login_at else None,
        "created_at": a.created_at.isoformat() if a.created_at else None,
    }


@router.get("/me", response_model=None)
async def admin_me(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
):
    """The signed-in admin, their role and effective permissions."""
    return success(
        {
            "admin": {
                "id": str(admin.id),
                "email": admin.email,
                "full_name": admin.full_name,
                "role": admin.role.value,
            },
            "permissions": sorted(PERMISSIONS[admin.role]),
            "mfa_enrolled": AdminTotpService(db).is_enrolled(admin.id),
        },
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/admins", response_model=None)
async def admin_list_admins(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("admins.manage"))],
    db: Annotated[Session, Depends(get_db)],
):
    items = [_admin_dict(a) for a in AdminManagementService(db).list()]
    return success(
        {"items": items, "total": len(items)},
        request_id=getattr(request.state, "request_id", None),
    )


class CreateAdminRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    full_name: str = Field(min_length=2, max_length=80)
    role: AdminRole
    # Initial password, handed over out of band; the new admin sets up two-factor
    # at their first sign-in.
    password: str = Field(min_length=12, max_length=200)


class UpdateAdminRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: AdminRole | None = None
    is_active: bool | None = None
    reason: str = Field(min_length=3, max_length=500)


def _raise(exc: AdminManagementError):
    raise HTTPException(
        status_code=exc.status, detail={"code": exc.code, "message": exc.message}
    ) from exc


@router.post(
    "/admins",
    response_model=None,
    status_code=201,
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def admin_create_admin(
    body: CreateAdminRequest,
    request: Request,
    response: Response,
    admin: Annotated[AdminUser, Depends(require_permission("admins.manage"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
):
    """Creates the admin now, except a role that can approve requests (**super admin,
    finance, compliance**), which needs a second person's approval: that returns **202** with the approval request (the
    password is stored only as a hash inside it)."""
    if holds_approve_permission(body.role):
        try:
            approval = AdminApprovalService.request(
                db, actor=admin, action_type="admin.create_privileged",
                payload={"email": body.email, "full_name": body.full_name,
                         "role": body.role.value, "password_hash": hash_password(body.password)},
                reason=f"Create {body.role.value} admin {body.email.strip().lower()}", request=request,
            )
        except AdminApprovalError as exc:
            raise HTTPException(
                status_code=exc.status, detail={"code": exc.code, "message": exc.message}
            ) from exc
        response.status_code = 202
        return success(
            {"approval_required": True, "approval": AdminApprovalService.serialize(db, approval, admin)},
            request_id=getattr(request.state, "request_id", None),
        )
    try:
        created = AdminManagementService(db).create(
            actor=admin, email=body.email, full_name=body.full_name, role=body.role,
            password=body.password, request=request,
        )
    except AdminManagementError as exc:
        _raise(exc)
    return success(_admin_dict(created), request_id=getattr(request.state, "request_id", None))


@router.patch(
    "/admins/{admin_id}",
    response_model=None,
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def admin_update_admin(
    admin_id: UUID,
    body: UpdateAdminRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("admins.manage"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
    store: Annotated[AdminSessionStore, Depends(get_admin_session_store)],
    response: Response,
):
    """Switching ``is_active`` happens now. Changing the **role** needs a second
    person's approval and returns **202** with the approval request; send role and
    is_active in separate requests."""
    if body.role is not None:
        if body.is_active is not None:
            raise HTTPException(
                status_code=422,
                detail={"code": "ONE_CHANGE_AT_A_TIME",
                        "message": "Change the role and the active flag in separate requests."},
            )
        try:
            approval = AdminApprovalService.request(
                db, actor=admin, action_type="admin.role_change",
                payload={"admin_id": str(admin_id), "role": body.role.value},
                reason=body.reason, request=request,
            )
        except AdminApprovalError as exc:
            raise HTTPException(
                status_code=exc.status, detail={"code": exc.code, "message": exc.message}
            ) from exc
        response.status_code = 202
        return success(
            {"approval_required": True, "approval": AdminApprovalService.serialize(db, approval, admin)},
            request_id=getattr(request.state, "request_id", None),
        )
    try:
        updated = AdminManagementService(db).update(
            actor=admin, admin_id=admin_id, role=body.role, is_active=body.is_active,
            reason=body.reason, request=request,
        )
    except AdminManagementError as exc:
        _raise(exc)
    if not updated.is_active:
        # Switching an admin off ends every session they hold, so reactivating
        # them later cannot bring an old cookie back to life.
        await store.revoke_all(str(updated.id))
    return success(_admin_dict(updated), request_id=getattr(request.state, "request_id", None))
