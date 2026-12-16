"""The admin Rewards screen: referral, one off bonus, weekly task and cashback
terms, with a preview of exactly what users read.

The referral, bonus and task terms are ``app_settings`` keys and change through
``PUT /admin/settings/{key}``. Cashback lines are rows, changed here. Both are a
request that a second admin approves."""

from decimal import Decimal
from typing import Annotated, Any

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
from app.core.config import settings
from app.db.models.admin_user import AdminUser
from app.services import cashback_rule_service
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.app_setting_admin_service import AppSettingAdminService
from app.services.app_setting_service import AppSettingService
from app.services.earn_program import (
    TASKS,
    EarnProgram,
    cashback_lines,
    money,
    referral_ladder,
)
from app.services.reward_settings import referral_rules, referral_terms
from app.utils.responses import success

router = APIRouter(prefix="/admin", tags=["admin-rewards"])


class CashbackChangeRequest(BaseModel):
    """Only the fields sent are changed. ``daily_cap`` / ``monthly_cap`` sent as
    null removes that cap."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=500)
    enabled: bool | None = None
    rate: str | int | float | None = None
    min_amount: str | int | float | None = None
    daily_cap: str | int | float | None = None
    monthly_cap: str | int | float | None = None


def _preview(db: Session) -> dict[str, Any]:
    """What a user reads today, built by the same code that serves the app. Flags
    are reported separately, so a switched off program is still previewed."""
    svc = AppSettingService(db=db, ttl_seconds=0)
    program = EarnProgram(db, svc)
    terms = referral_terms(svc)
    bonuses = program.milestones()
    return {
        "referral_ladder": [
            {k: row[k] for k in ("count", "reward", "bonus", "bonus_reward")}
            for row in referral_ladder(terms, bonuses)
        ],
        "referral_rules": referral_rules(terms, bonuses),
        "cashback_lines": [line["text"] for line in cashback_lines(db, preview=True)],
        "tasks": [
            {
                "id": task.id,
                "title": task.title,
                "hint": program._task_hint(task),  # noqa: SLF001 (same copy as the app)
                "reward": money(Decimal(program.task_reward(task))),
            }
            for task in TASKS
            if program.task_listed(task)
        ],
    }


@router.get("/rewards", response_model=None)
async def get_rewards(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("settings.view"))],
    db: Annotated[Session, Depends(get_db)],
):
    return success(
        {
            # Server switches (env): a term takes effect only where its switch is on.
            "switches": {
                "cashback": settings.CASHBACK_ENABLED,
                "weekly_tasks_and_bonuses": settings.TASKS_ENABLED,
                "referrals": AppSettingService(db=db, ttl_seconds=0).get_bool(
                    "REFERRAL_ENABLED", default=True
                ),
            },
            "settings": [
                item
                for item in AppSettingAdminService.describe_all(db)
                if item["group"] == "rewards"
            ],
            "cashback_rules": cashback_rule_service.describe_all(db),
            "preview": _preview(db),
        },
        request_id=getattr(request.state, "request_id", None),
    )


@router.put(
    "/rewards/cashback/{service_key}",
    response_model=None,
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def change_cashback_rule(
    service_key: str,
    body: CashbackChangeRequest,
    request: Request,
    response: Response,
    admin: Annotated[AdminUser, Depends(require_permission("settings.view"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
):
    """Always **202** with the approval request: the old terms stay in force until
    a second admin approves."""
    changes = body.model_dump(exclude={"reason"}, exclude_unset=True)
    try:
        approval = AdminApprovalService.request(
            db,
            actor=admin,
            action_type=cashback_rule_service.ACTION,
            payload={"service_key": service_key, "changes": changes},
            reason=body.reason,
            request=request,
        )
    except AdminApprovalError as exc:
        detail: dict = {"code": exc.code, "message": exc.message}
        if exc.details:
            detail["details"] = exc.details
        raise HTTPException(status_code=exc.status, detail=detail) from exc
    response.status_code = 202
    return success(
        {
            "approval_required": True,
            "approval": AdminApprovalService.serialize(db, approval, admin),
        },
        request_id=getattr(request.state, "request_id", None),
    )
