"""Admin AML case routes (AML plan 4.4, Task 8).

All under ``/admin/aml`` and all need ``aml.work`` (compliance and super
admin). Support and finance never see cases (tipping off).

* ``GET /cases``, ``POST /cases`` (open), ``GET /cases/{id}`` (an audited view)
* ``POST /alerts/{id}/to-case`` opens a case from one alert
* ``PATCH /cases/{id}`` (status, priority, assignee, with a reason)
* ``POST /cases/{id}/notes`` (append only), ``POST /cases/{id}/links``
* ``POST /cases/{id}/attachments`` (multipart: PDF, PNG or JPG, 5 MB) and
  ``GET /cases/{id}/attachments/{aid}`` (audited download, fresh second factor)
* ``POST /cases/{id}/suspicion`` starts the 24 hour STR clock
* ``POST /cases/{id}/decision`` (fresh second factor): closes the case and,
  for restrict, suspend and close, runs the 4.1 user access action
* ``GET`` and ``POST /users/{id}/risk``: the customer risk rating; lowering
  ``high`` answers **202** with a ``user.risk_lower`` approval
"""

import logging
from typing import Annotated, Literal
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import (
    get_db,
    get_token_store,
    require_admin,
    require_admin_csrf,
    require_permission,
    require_step_up,
)
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminUser
from app.db.models.aml_case import (
    ATTACHMENT_MAX_BYTES,
    CASE_DECISIONS,
    CASE_LINK_TYPES,
    CASE_PRIORITIES,
    CASE_SOURCES,
    CASE_STATUSES,
    AmlCase,
)
from app.db.models.user import User
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.admin_audit_service import AdminAuditService
from app.services.aml import risk_rating
from app.services.aml.case_service import (
    CaseError,
    CaseService,
    attachment_dict,
    case_detail,
    case_summary,
)
from app.services.token_store import TokenStore
from app.services.user_access_service import UserAccessError
from app.utils.responses import success

log = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/aml", tags=["admin-aml-cases"])

_WRITE_DEPS = [Depends(require_admin), Depends(require_admin_csrf)]
_PAGE_MAX = 100
_Work = Annotated[AdminUser, Depends(require_permission("aml.work"))]
_Db = Annotated[Session, Depends(get_db)]


def _rid(request: Request):
    return getattr(request.state, "request_id", None)


def _http(exc: CaseError | AdminApprovalError | UserAccessError | risk_rating.RiskRatingError):
    detail: dict = {"code": exc.code, "message": exc.message}
    if getattr(exc, "details", None):
        detail["details"] = exc.details
    return HTTPException(status_code=exc.status, detail=detail)


def _bad_filter(name: str) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={"code": "INVALID_FILTER", "message": f"Invalid {name}", "details": {"field": name}},
    )


def _approval_202(
    db: Session, approval: AdminApproval, admin: AdminUser, request, response, **extra
):
    response.status_code = 202
    return success(
        {
            "approval_required": True,
            "approval": AdminApprovalService.serialize(db, approval, admin),
            **extra,
        },
        request_id=_rid(request),
    )


def _rollback_and_raise(db: Session, exc) -> HTTPException:
    db.rollback()
    return _http(exc)


# ── bodies ────────────────────────────────────────────────────────────────


class CaseOpenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(min_length=1, max_length=64)
    source: Literal["alert", "manual", "transfer_report", "anchor_request", "law_enforcement"]
    alert_ids: list[str] = Field(default_factory=list, max_length=50)
    priority: Literal["low", "medium", "high"] | None = None
    note: str | None = Field(default=None, max_length=4000)


class AlertToCaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    priority: Literal["low", "medium", "high"] | None = None
    note: str | None = Field(default=None, max_length=4000)


class CasePatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["open", "investigating", "pending_decision"] | None = None
    priority: Literal["low", "medium", "high"] | None = None
    assigned_to: str | None = Field(default=None, max_length=64)
    reason: str = Field(min_length=3, max_length=2000)


class CaseNoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: str = Field(min_length=1, max_length=4000)


class CaseLinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    link_type: Literal["alert", "transaction", "report", "screening"]
    target_id: str = Field(min_length=1, max_length=64)


class SuspicionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=2000)


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal[
        "clear",
        "restrict",
        "suspend",
        "close_account",
        "file_str",
        "refer_to_anchor",
        "refer_to_authorities",
    ]
    # Every decision needs a reason; the service gives the exact error.
    reason: str = Field(default="", max_length=2000)
    notify: bool = True
    notify_off_reason: str | None = Field(default=None, max_length=500)


class RiskChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rating: Literal["low", "medium", "high"]
    reason: str = Field(default="", max_length=1000)


assert set(CASE_SOURCES) == set(CaseOpenRequest.model_fields["source"].annotation.__args__)
assert set(CASE_DECISIONS) == set(DecisionRequest.model_fields["decision"].annotation.__args__)
assert set(CASE_LINK_TYPES) == set(CaseLinkRequest.model_fields["link_type"].annotation.__args__)


# ── cases ─────────────────────────────────────────────────────────────────


@router.get("/cases", response_model=None)
async def list_cases(
    request: Request,
    admin: _Work,
    db: _Db,
    status: str | None = Query(default=None),
    priority: str | None = Query(default=None),
    user_id: str | None = Query(default=None),
    assigned_to: str | None = Query(default=None, description="an admin id, or 'me'"),
    limit: int = Query(default=50, ge=1, le=_PAGE_MAX),
    offset: int = Query(default=0, ge=0),
):
    q = db.query(AmlCase)
    if status is not None:
        if status == "active":
            q = q.filter(AmlCase.status != "closed")
        elif status in CASE_STATUSES:
            q = q.filter(AmlCase.status == status)
        else:
            raise _bad_filter("status")
    if priority is not None:
        if priority not in CASE_PRIORITIES:
            raise _bad_filter("priority")
        q = q.filter(AmlCase.priority == priority)
    for name, raw, col in (
        ("user_id", user_id, AmlCase.user_id),
        ("assigned_to", assigned_to, AmlCase.assigned_to),
    ):
        if raw is None:
            continue
        if name == "assigned_to" and raw == "me":
            q = q.filter(col == admin.id)
            continue
        try:
            q = q.filter(col == UUID(raw))
        except ValueError:
            raise _bad_filter(name) from None
    total = q.count()
    rows = (
        q.order_by(AmlCase.sla_due_at.asc(), AmlCase.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return success(
        {
            "items": [case_summary(c) for c in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
        },
        request_id=_rid(request),
    )


@router.post("/cases", response_model=None, status_code=201, dependencies=_WRITE_DEPS)
async def open_case(body: CaseOpenRequest, request: Request, admin: _Work, db: _Db):
    try:
        case = CaseService.open(
            db,
            actor=admin,
            user_id=body.user_id,
            source=body.source,
            alert_ids=body.alert_ids,
            note=body.note,
            priority=body.priority,
            request=request,
        )
        db.commit()
    except CaseError as exc:
        raise _rollback_and_raise(db, exc) from None
    return success(case_detail(db, case), request_id=_rid(request))


@router.post(
    "/alerts/{alert_id}/to-case", response_model=None, status_code=201, dependencies=_WRITE_DEPS
)
async def open_case_from_alert(
    alert_id: str, body: AlertToCaseRequest, request: Request, admin: _Work, db: _Db
):
    """A new case for the alert's customer, holding this alert."""
    try:
        case = CaseService.open_from_alert(
            db,
            actor=admin,
            alert_id=alert_id,
            note=body.note,
            priority=body.priority,
            request=request,
        )
        db.commit()
    except CaseError as exc:
        raise _rollback_and_raise(db, exc) from None
    return success(case_detail(db, case), request_id=_rid(request))


@router.get("/cases/{case_id}", response_model=None)
async def get_case(case_id: str, request: Request, admin: _Work, db: _Db):
    """The full case. Viewing it is an audited action (plan 4.4)."""
    try:
        case = CaseService.get(db, case_id)
    except CaseError as exc:
        raise _http(exc) from None
    AdminAuditService.record(
        db,
        actor=admin,
        action="case.view",
        target_type="aml_case",
        target_id=str(case.id),
        request=request,
    )
    db.commit()
    return success(case_detail(db, case), request_id=_rid(request))


@router.patch("/cases/{case_id}", response_model=None, dependencies=_WRITE_DEPS)
async def update_case(
    case_id: str, body: CasePatchRequest, request: Request, admin: _Work, db: _Db
):
    try:
        case = CaseService.update(
            db,
            actor=admin,
            case_id=case_id,
            reason=body.reason,
            status=body.status,
            priority=body.priority,
            assigned_to=body.assigned_to,
            request=request,
        )
        db.commit()
    except CaseError as exc:
        raise _rollback_and_raise(db, exc) from None
    return success(case_summary(case), request_id=_rid(request))


@router.post(
    "/cases/{case_id}/notes", response_model=None, status_code=201, dependencies=_WRITE_DEPS
)
async def add_case_note(
    case_id: str, body: CaseNoteRequest, request: Request, admin: _Work, db: _Db
):
    try:
        note = CaseService.add_note(
            db, actor=admin, case_id=case_id, body=body.body, request=request
        )
        db.commit()
    except CaseError as exc:
        raise _rollback_and_raise(db, exc) from None
    return success(
        {
            "id": str(note.id),
            "case_id": note.target_id,
            "author_id": str(note.author_id),
            "body": note.body,
            "created_at": note.created_at.isoformat(),
        },
        request_id=_rid(request),
    )


@router.post(
    "/cases/{case_id}/links", response_model=None, status_code=201, dependencies=_WRITE_DEPS
)
async def link_case(case_id: str, body: CaseLinkRequest, request: Request, admin: _Work, db: _Db):
    try:
        link = CaseService.link(
            db,
            actor=admin,
            case_id=case_id,
            link_type=body.link_type,
            target_id=body.target_id,
            request=request,
        )
        db.commit()
    except CaseError as exc:
        raise _rollback_and_raise(db, exc) from None
    return success(
        {
            "id": str(link.id),
            "case_id": str(link.case_id),
            "link_type": link.link_type,
            "target_id": link.target_id,
            "created_at": link.created_at.isoformat(),
        },
        request_id=_rid(request),
    )


@router.post(
    "/cases/{case_id}/attachments",
    response_model=None,
    status_code=201,
    dependencies=_WRITE_DEPS,
)
async def upload_case_attachment(
    case_id: str,
    request: Request,
    admin: _Work,
    db: _Db,
    file: UploadFile = File(...),
    filename: str | None = Form(default=None, max_length=160),
):
    """Multipart ``file`` (PDF, PNG or JPG, 5 MB at most). The type is read
    from the file's bytes, not trusted from the browser."""
    # One byte past the cap, so an oversized file is refused without reading it all.
    data = await file.read(ATTACHMENT_MAX_BYTES + 1)
    try:
        att = CaseService.attach(
            db,
            actor=admin,
            case_id=case_id,
            filename=filename or file.filename,
            mime=file.content_type,
            data=data,
            request=request,
        )
        db.commit()
    except CaseError as exc:
        raise _rollback_and_raise(db, exc) from None
    return success(attachment_dict(att), request_id=_rid(request))


@router.get("/cases/{case_id}/attachments/{attachment_id}", response_model=None)
async def download_case_attachment(
    case_id: str,
    attachment_id: str,
    request: Request,
    admin: _Work,
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: _Db,
) -> Response:
    """The decrypted file, as an attachment. Audited before it is sent."""
    try:
        att, data = CaseService.download(
            db, actor=admin, case_id=case_id, attachment_id=attachment_id, request=request
        )
        db.commit()
    except CaseError as exc:
        raise _rollback_and_raise(db, exc) from None
    return Response(
        content=data,
        media_type=att.mime,
        headers={
            "Content-Disposition": f'attachment; filename="{att.filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/cases/{case_id}/suspicion", response_model=None, dependencies=_WRITE_DEPS)
async def mark_suspicion(
    case_id: str,
    body: SuspicionRequest,
    request: Request,
    admin: _Work,
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: _Db,
):
    try:
        case = CaseService.mark_suspicion_formed(
            db, actor=admin, case_id=case_id, reason=body.reason, request=request
        )
        db.commit()
    except CaseError as exc:
        raise _rollback_and_raise(db, exc) from None
    return success(case_summary(case), request_id=_rid(request))


@router.post("/cases/{case_id}/decision", response_model=None, dependencies=_WRITE_DEPS)
async def decide_case(
    case_id: str,
    body: DecisionRequest,
    request: Request,
    response: Response,
    admin: _Work,
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: _Db,
    token_store: Annotated[TokenStore, Depends(get_token_store)],
):
    """Close the case with a decision. ``restrict`` and ``suspend`` apply at
    once; ``close_account`` answers **202** with the 4.1 close approval."""
    try:
        out = CaseService.decide(
            db,
            actor=admin,
            case_id=case_id,
            decision=body.decision,
            reason=body.reason,
            notify=body.notify,
            notify_off_reason=body.notify_off_reason,
            request=request,
        )
        db.commit()
    except (CaseError, UserAccessError, AdminApprovalError) as exc:
        raise _rollback_and_raise(db, exc) from None
    case: AmlCase = out["case"]
    if out["revoke_sessions"]:
        # After the commit. If Redis is down the user is still locked out: the
        # state gate refuses every token of a suspended user.
        try:
            await token_store.revoke_all(user_id=str(case.user_id))
        except Exception as exc:  # noqa: BLE001
            log.warning("revoke_all after case decision failed err=%s", type(exc).__name__)
    db.expire_all()
    case = CaseService.get(db, case.id)
    if out["approval"] is not None:
        return _approval_202(
            db,
            out["approval"],
            admin,
            request,
            response,
            case=case_summary(case),
            access=out["access"],
        )
    return success({"case": case_summary(case), "access": out["access"]}, request_id=_rid(request))


# ── customer risk rating ──────────────────────────────────────────────────


def _risk_body(db: Session, user: User) -> dict:
    return {
        "user_id": str(user.id),
        "aml_risk_rating": user.aml_risk_rating or "low",
        "history": risk_rating.history(db, user.id),
    }


def _user_or_404(db: Session, user_id: str) -> User:
    try:
        uid = UUID(user_id)
    except ValueError:
        uid = None
    user = db.get(User, uid) if uid else None
    if user is None:
        raise HTTPException(
            status_code=404, detail={"code": "USER_NOT_FOUND", "message": "User not found"}
        )
    return user


@router.get("/users/{user_id}/risk", response_model=None)
async def get_user_risk(user_id: str, request: Request, admin: _Work, db: _Db):
    return success(_risk_body(db, _user_or_404(db, user_id)), request_id=_rid(request))


@router.post("/users/{user_id}/risk", response_model=None, dependencies=_WRITE_DEPS)
async def change_user_risk(
    user_id: str,
    body: RiskChangeRequest,
    request: Request,
    response: Response,
    admin: _Work,
    db: _Db,
):
    """Raise, or move between low and medium: applies now. Lowering from
    ``high``: **202** with a ``user.risk_lower`` approval for a second admin."""
    try:
        out = risk_rating.change_rating(
            db,
            actor=admin,
            user_id=user_id,
            rating=body.rating,
            reason=body.reason,
            request=request,
        )
        if isinstance(out, AdminApproval):
            return _approval_202(db, out, admin, request, response)
        db.commit()
    except (risk_rating.RiskRatingError, AdminApprovalError) as exc:
        raise _rollback_and_raise(db, exc) from None
    db.expire_all()
    return success(_risk_body(db, _user_or_404(db, user_id)), request_id=_rid(request))
