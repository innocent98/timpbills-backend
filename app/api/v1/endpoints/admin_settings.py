"""Runtime settings the admin console may change (AML plan Task 4)."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import (
    get_db,
    require_admin,
    require_admin_csrf,
    require_permission,
    require_step_up,
)
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminUser
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.app_setting_admin_service import AppSettingAdminService, SettingError
from app.utils.responses import success

router = APIRouter(prefix="/admin", tags=["admin-settings"])


class SetSettingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str | int | float | bool
    reason: str = Field(min_length=3, max_length=500)


@router.get("/settings", response_model=None)
async def list_settings(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("settings.view"))],
    db: Annotated[Session, Depends(get_db)],
):
    items = AppSettingAdminService.describe_all(db)
    return success({"items": items, "total": len(items)},
                   request_id=getattr(request.state, "request_id", None))


@router.put(
    "/settings/{key}", response_model=None,
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def set_setting(
    key: str,
    body: SetSettingRequest,
    request: Request,
    response: Response,
    admin: Annotated[AdminUser, Depends(require_permission("settings.view"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
):
    """A change that needs a second person returns **202** with the approval
    request; the old value stays in force until it is approved. A change that does
    not need one returns 200 with before and after."""
    try:
        result = AppSettingAdminService.set(
            db, actor=admin, key=key, value=body.value, reason=body.reason, request=request
        )
    except SettingError as exc:
        detail: dict = {"code": exc.code, "message": exc.message}
        if exc.details:
            detail["details"] = exc.details
        raise HTTPException(status_code=exc.status, detail=detail) from exc
    except AdminApprovalError as exc:
        detail = {"code": exc.code, "message": exc.message}
        if exc.details:
            detail["details"] = exc.details
        raise HTTPException(status_code=exc.status, detail=detail) from exc
    rid = getattr(request.state, "request_id", None)
    if isinstance(result, AdminApproval):
        response.status_code = 202
        return success(
            {"approval_required": True, "approval": AdminApprovalService.serialize(db, result, admin)},
            request_id=rid,
        )
    return success(
        {"approval_required": False, "key": result.key, "before": result.before, "after": result.after},
        request_id=rid,
    )
