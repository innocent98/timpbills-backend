"""/admin/businesses: compliance review of business customers (business plan
4.4 and 4.9, Task B5).

Permissions: ``business.view`` (support, compliance, super admin) reads the
queue and the profile; ``business.review`` (compliance, super admin) claims,
asks for changes, rejects, decides screening matches and downloads
documents; ``business.approve`` approves; a business with a PEP officer
needs ``business.approve_pep`` or a second approver. Every write and every
document download writes the chained admin audit row in the same
transaction. Approve, reject, screening decisions and downloads need a fresh
second factor (step up). Officer identity numbers are masks only.
"""

from __future__ import annotations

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
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.business_admin_service import BusinessAdminError, BusinessAdminService
from app.services.business_review_reasons import CHANGE_REASONS, REJECT_REASONS
from app.utils.responses import success

router = APIRouter(prefix="/admin/businesses", tags=["admin-businesses"])

_WRITE_DEPS = [Depends(require_admin), Depends(require_admin_csrf)]


class ClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str | None = Field(default=None, max_length=1000)


class RequestChangesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reasons: list[str] = Field(min_length=1, max_length=len(CHANGE_REASONS))
    note: str = Field(min_length=3, max_length=1000)  # internal, never shown to the customer


class RejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason_code: str = Field(max_length=48)
    note: str = Field(min_length=3, max_length=1000)


class ApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(min_length=3, max_length=1000)


class ScreeningDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["false_positive", "pep", "sanctions"]
    note: str = Field(min_length=3, max_length=1000)


def _rid(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


def _http(exc: BusinessAdminError | AdminApprovalError) -> HTTPException:
    detail: dict = {"code": exc.code, "message": exc.message}
    if exc.details:
        detail["details"] = exc.details
    return HTTPException(status_code=exc.status, detail=detail)


@router.get("", response_model=None)
async def list_businesses(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("business.view"))],
    db: Annotated[Session, Depends(get_db)],
    status: str | None = Query(default=None),
    risk: str | None = Query(default=None),
    overdue: bool | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """The review queue, oldest submission first, with the review clock
    (AML plan N7: high risk 1 business day, medium 3, low 7). Without
    ``status`` every business except drafts is listed."""
    try:
        data = BusinessAdminService(db).list_queue(
            admin, status=status, risk=risk, overdue=overdue, limit=limit, offset=offset
        )
    except BusinessAdminError as exc:
        raise _http(exc) from exc
    return success(data, request_id=_rid(request))


@router.get("/reasons", response_model=None)
async def list_reasons(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("business.review"))],
) -> dict:
    """The reason lists for request changes (with the exact customer text)
    and reject (internal codes; the customer sees one neutral sentence)."""
    return success(
        {
            "change_reasons": [
                {"code": c, "customer_message": m} for c, m in CHANGE_REASONS.items()
            ],
            "reject_reasons": sorted(REJECT_REASONS),
        },
        request_id=_rid(request),
    )


@router.get("/{business_id}", response_model=None)
async def get_business(
    business_id: UUID,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("business.view"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Profile, officers (masked identity numbers), documents, Anchor state,
    events and account. The view is audited."""
    try:
        data = BusinessAdminService(db).detail(admin, business_id, audit=True, request=request)
    except BusinessAdminError as exc:
        raise _http(exc) from exc
    return success(data, request_id=_rid(request))


@router.get("/{business_id}/documents/{document_id}", response_model=None)
async def download_document(
    business_id: UUID,
    document_id: UUID,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("business.review"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
) -> Response:
    """The decrypted file, as an attachment. Audited before it is sent."""
    try:
        data, mime, name = BusinessAdminService(db).download_document(
            admin, business_id, document_id, request=request
        )
    except BusinessAdminError as exc:
        raise _http(exc) from exc
    return Response(
        content=data,
        media_type=mime,
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _detail(db: Session, admin: AdminUser, business_id: UUID) -> dict:
    db.expire_all()
    return BusinessAdminService(db).detail(admin, business_id)


@router.post("/{business_id}/claim", response_model=None, dependencies=_WRITE_DEPS)
async def claim_business(
    business_id: UUID,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("business.review"))],
    db: Annotated[Session, Depends(get_db)],
    body: ClaimRequest | None = None,
) -> dict:
    """``submitted`` to ``in_review``, assigned to the caller."""
    try:
        BusinessAdminService(db).claim(
            admin, business_id, note=body.note if body else None, request=request
        )
    except BusinessAdminError as exc:
        raise _http(exc) from exc
    return success(_detail(db, admin, business_id), request_id=_rid(request))


@router.post("/{business_id}/request-changes", response_model=None, dependencies=_WRITE_DEPS)
async def request_changes(
    business_id: UUID,
    body: RequestChangesRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("business.review"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """``in_review`` to ``changes_requested``. The customer sees only the
    neutral text of each reason; the note stays internal."""
    try:
        BusinessAdminService(db).request_changes(
            admin, business_id, reasons=body.reasons, note=body.note, request=request
        )
    except BusinessAdminError as exc:
        raise _http(exc) from exc
    return success(_detail(db, admin, business_id), request_id=_rid(request))


@router.post("/{business_id}/reject", response_model=None, dependencies=_WRITE_DEPS)
async def reject_business(
    business_id: UUID,
    body: RejectRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("business.review"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """``in_review`` to ``rejected`` (final; the owner may start again after
    30 days). The reason code is internal."""
    try:
        BusinessAdminService(db).reject(
            admin, business_id, reason_code=body.reason_code, note=body.note, request=request
        )
    except BusinessAdminError as exc:
        raise _http(exc) from exc
    return success(_detail(db, admin, business_id), request_id=_rid(request))


@router.post("/{business_id}/approve", response_model=None, dependencies=_WRITE_DEPS)
async def approve_business(
    business_id: UUID,
    body: ApproveRequest,
    request: Request,
    response: Response,
    admin: Annotated[AdminUser, Depends(require_permission("business.approve"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """200: the approval is recorded and the send to Anchor is queued (the
    business moves to ``kyb_submitted`` when the send runs; poll the detail).
    202: a PEP officer and no ``business.approve_pep``: a
    ``business.approve_pep`` request now waits in the approvals inbox."""
    try:
        out = BusinessAdminService(db).approve(admin, business_id, note=body.note, request=request)
    except (BusinessAdminError, AdminApprovalError) as exc:
        raise _http(exc) from exc
    if out.outcome == "approval_requested":
        response.status_code = 202
        return success(
            {
                "outcome": out.outcome,
                "approval": AdminApprovalService.serialize(db, out.approval, viewer=admin),
            },
            request_id=_rid(request),
        )
    return success(
        {
            "outcome": out.outcome,
            "kyb_send_queued": out.kyb_send_queued,
            "business": _detail(db, admin, business_id),
        },
        request_id=_rid(request),
    )


@router.post(
    "/{business_id}/officers/{officer_id}/screening",
    response_model=None,
    dependencies=_WRITE_DEPS,
)
async def decide_screening(
    business_id: UUID,
    officer_id: UUID,
    body: ScreeningDecisionRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("business.review"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Decide an open screening match: ``false_positive`` clears it, ``pep``
    clears it and marks the officer a PEP, ``sanctions`` confirms it (approval
    stays blocked)."""
    try:
        BusinessAdminService(db).screening_decision(
            admin,
            business_id,
            officer_id,
            decision=body.decision,
            note=body.note,
            request=request,
        )
    except BusinessAdminError as exc:
        raise _http(exc) from exc
    return success(_detail(db, admin, business_id), request_id=_rid(request))
