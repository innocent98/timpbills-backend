"""Admin AML monitoring routes (AML plan 4.3, Task 7). Compliance and super
admin only: support and finance never see AML data (tipping off).

* ``GET /admin/aml/rules``: the rules, their thresholds and the engine mode.
* ``PUT /admin/aml/rules/{code}``: never changes a rule directly; answers
  **202** with an approval request a second admin approves (N8).
* ``GET /admin/aml/alerts`` and ``/{id}``: the queue and one alert with what a
  reviewer needs. Opening one is audited.
* ``PATCH /admin/aml/alerts/{id}``: assign, start review or close, with a
  fresh second factor and an audit row.

Opening a case from an alert is Task 8's route.
"""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import (
    get_db,
    require_admin,
    require_admin_csrf,
    require_permission,
    require_step_up,
)
from app.db.models.admin_user import AdminUser
from app.db.models.aml_alert import ALERT_OPEN_STATUSES, ALERT_SEVERITIES, ALERT_STATUSES, AmlAlert
from app.db.models.aml_rule import AmlRule
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.admin_audit_service import AdminAuditService
from app.services.aml import rule_service
from app.services.aml.alert_admin import (
    AlertError,
    alert_detail,
    alert_dict,
    get_alert,
    rule_names,
    update_alert,
    user_names,
)
from app.services.aml.engine import engine_mode, read_cursor
from app.services.aml.rule_service import RuleError, rule_dict
from app.utils.responses import success

router = APIRouter(prefix="/admin/aml", tags=["admin-aml"])

_WRITE_DEPS = [Depends(require_admin), Depends(require_admin_csrf)]
_PAGE_MAX = 100


def _rid(request: Request):
    return getattr(request.state, "request_id", None)


def _http(exc: AdminApprovalError | RuleError | AlertError) -> HTTPException:
    detail: dict = {"code": exc.code, "message": exc.message}
    if exc.details:
        detail["details"] = exc.details
    return HTTPException(status_code=exc.status, detail=detail)


def _alert_id(raw: str) -> UUID:
    try:
        return UUID(raw)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=404, detail={"code": "ALERT_NOT_FOUND", "message": "Alert not found"}
        ) from None


def _bad_filter(name: str) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={"code": "INVALID_FILTER", "message": f"Invalid {name}", "details": {"field": name}},
    )


class RuleChangeRequest(BaseModel):
    """Only the fields to change; unnamed thresholds keep their values."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    severity: Literal["low", "medium", "high"] | None = None
    action: Literal["alert", "hold"] | None = None
    params: dict | None = None
    reason: str = Field(min_length=3, max_length=1000)


class AlertUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["new", "in_review", "closed_false_positive", "closed_no_action"] | None = None
    assigned_to: UUID | None = None
    closing_note: str | None = Field(default=None, max_length=1000)


# ── rules ─────────────────────────────────────────────────────────────────


@router.get("/rules", response_model=None)
async def list_rules(
    request: Request,
    _admin: Annotated[AdminUser, Depends(require_permission("aml.work"))],
    db: Annotated[Session, Depends(get_db)],
):
    cursor = read_cursor(db)
    rows = db.query(AmlRule).order_by(AmlRule.code).all()
    return success(
        {
            "engine_mode": engine_mode(db),
            "last_full_run_at": cursor.isoformat() if cursor else None,
            "rules": [rule_dict(r) for r in rows],
        },
        request_id=_rid(request),
    )


@router.put("/rules/{code}", response_model=None, status_code=202, dependencies=_WRITE_DEPS)
async def request_rule_change(
    code: str,
    body: RuleChangeRequest,
    request: Request,
    response: Response,
    admin: Annotated[AdminUser, Depends(require_permission("aml.rules.request"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Always **202**: asks a second admin to approve the new values."""
    try:
        payload = rule_service.build_change(db, code, body.model_dump(exclude={"reason"}))
        approval = AdminApprovalService.request(
            db,
            actor=admin,
            action_type="aml.rule.update",
            payload=payload,
            reason=body.reason,
            request=request,
        )
    except (RuleError, AdminApprovalError) as exc:
        db.rollback()
        raise _http(exc) from exc
    response.status_code = 202
    return success(
        {
            "approval_required": True,
            "approval": AdminApprovalService.serialize(db, approval, admin),
        },
        request_id=_rid(request),
    )


# ── alerts ────────────────────────────────────────────────────────────────


@router.get("/alerts", response_model=None)
async def list_alerts(
    request: Request,
    _admin: Annotated[AdminUser, Depends(require_permission("aml.work"))],
    db: Annotated[Session, Depends(get_db)],
    status: str | None = Query(default=None, max_length=24),
    severity: str | None = Query(default=None, max_length=8),
    rule: str | None = Query(default=None, max_length=16),
    user_id: str | None = Query(default=None, max_length=64),
    assigned_to: str | None = Query(default=None, max_length=64),
    shadow: bool | None = Query(default=None),
    overdue: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=_PAGE_MAX),
    offset: int = Query(default=0, ge=0, le=100_000),
):
    """Newest first. ``status`` may be ``open`` (new and in review).
    ``counts`` cover every live open alert, whatever the filters."""
    now = datetime.now(UTC)
    q = db.query(AmlAlert)
    if status == "open":
        q = q.filter(AmlAlert.status.in_(ALERT_OPEN_STATUSES))
    elif status is not None:
        if status not in ALERT_STATUSES:
            raise _bad_filter("status")
        q = q.filter(AmlAlert.status == status)
    if severity is not None:
        if severity not in ALERT_SEVERITIES:
            raise _bad_filter("severity")
        q = q.filter(AmlAlert.severity == severity)
    if rule:
        q = q.filter(AmlAlert.rule_code == rule)
    for name, raw, column in (
        ("user_id", user_id, AmlAlert.user_id),
        ("assigned_to", assigned_to, AmlAlert.assigned_to),
    ):
        if raw:
            try:
                q = q.filter(column == UUID(raw))
            except ValueError:
                raise _bad_filter(name) from None
    if shadow is not None:
        q = q.filter(AmlAlert.shadow.is_(shadow))
    live_open = (
        AmlAlert.status.in_(ALERT_OPEN_STATUSES),
        AmlAlert.shadow.is_(False),
    )
    if overdue:
        q = q.filter(*live_open, AmlAlert.due_at < now)
    total = q.count()
    rows = q.order_by(AmlAlert.created_at.desc(), AmlAlert.id).offset(offset).limit(limit).all()
    names = rule_names(db)
    users = user_names(db, [r.user_id for r in rows])
    return success(
        {
            "items": [alert_dict(r, names=names, users=users, now=now) for r in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
            "counts": {
                "open": db.query(AmlAlert).filter(*live_open).count(),
                "overdue": db.query(AmlAlert).filter(*live_open, AmlAlert.due_at < now).count(),
            },
        },
        request_id=_rid(request),
    )


@router.get("/alerts/{alert_id}", response_model=None)
async def get_one_alert(
    alert_id: str,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("aml.work"))],
    db: Annotated[Session, Depends(get_db)],
):
    try:
        alert = get_alert(db, _alert_id(alert_id))
    except AlertError as exc:
        raise _http(exc) from exc
    data = alert_detail(db, alert, now=datetime.now(UTC))
    # The page shows a customer's data, so reading it is recorded.
    try:
        AdminAuditService.record(
            db,
            actor=admin,
            action="aml.alert.view",
            target_type="aml_alert",
            target_id=str(alert.id),
            request=request,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return success(data, request_id=_rid(request))


@router.patch("/alerts/{alert_id}", response_model=None, dependencies=_WRITE_DEPS)
async def patch_alert(
    alert_id: str,
    body: AlertUpdateRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("aml.work"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
):
    """``assigned_to: null`` unassigns; leave a field out to keep it."""
    changes = body.model_dump(exclude_unset=True)
    try:
        alert = update_alert(
            db, actor=admin, alert_id=_alert_id(alert_id), changes=changes, request=request
        )
        db.commit()
    except AlertError as exc:
        db.rollback()
        raise _http(exc) from exc
    now = datetime.now(UTC)
    return success(
        alert_dict(alert, names=rule_names(db), users=user_names(db, [alert.user_id]), now=now),
        request_id=_rid(request),
    )
