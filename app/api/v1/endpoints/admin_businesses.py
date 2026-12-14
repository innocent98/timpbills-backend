"""/admin/businesses: compliance review of business customers (business plan
4.4 and 4.9, Task B5).

Permissions: ``business.view`` (support, compliance, super admin) reads the
queue and the profile; ``business.review`` (compliance, super admin) claims,
asks for changes, rejects, decides screening matches and downloads
documents; ``business.approve`` approves; a business with a PEP officer
needs ``business.approve_pep`` or a second approver. ``business.suspend``
(compliance, super admin) suspends and reactivates; ``business.approve``
completes a periodic review. Every write and every document download writes
the chained admin audit row in the same transaction. Approve, reject,
screening decisions, suspend, reactivate, complete review and downloads need a
fresh second factor (step up). Officer identity numbers are masks only.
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
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminUser
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.business_admin_service import BusinessAdminError, BusinessAdminService
from app.services.business_compliance_service import BusinessComplianceService, ComplianceError
from app.services.business_review_reasons import CHANGE_REASONS, REJECT_REASONS
from app.services.business_risk_service import BusinessRiskError, change_rating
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


class NameScreeningDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["false_positive", "sanctions"]
    note: str = Field(min_length=3, max_length=1000)


class RiskRatingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rating: Literal["low", "medium", "high"]
    reason: str = Field(min_length=10, max_length=1000)


class SuspendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason_code: str = Field(max_length=40)
    note: str = Field(min_length=3, max_length=1000)


class NoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(min_length=3, max_length=1000)


def _rid(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


_ACTION_ERRORS = (ComplianceError, BusinessRiskError, AdminApprovalError)


def _http(
    exc: BusinessAdminError | AdminApprovalError | ComplianceError | BusinessRiskError,
) -> HTTPException:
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


def _pending(db: Session, approval: AdminApproval, admin: AdminUser) -> dict:
    return {
        "outcome": "approval_requested",
        "approval": AdminApprovalService.serialize(db, approval, viewer=admin),
    }


@router.post("/{business_id}/screening", response_model=None, dependencies=_WRITE_DEPS)
async def decide_name_screening(
    business_id: UUID,
    body: NameScreeningDecisionRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("business.review"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Decide an open match on the business name. ``sanctions`` confirms it: an
    AML case on the owner, and the business is rejected (not yet verified) or
    suspended (verified)."""
    try:
        BusinessComplianceService(db).name_screening_decision(
            admin, business_id, decision=body.decision, note=body.note, request=request
        )
    except _ACTION_ERRORS as exc:
        raise _http(exc) from exc
    return success(_detail(db, admin, business_id), request_id=_rid(request))


@router.post("/{business_id}/rescreen", response_model=None, dependencies=_WRITE_DEPS)
async def rescreen_business(
    business_id: UUID,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("business.review"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Screen the officers and the business name again."""
    try:
        BusinessComplianceService(db).rescreen(admin, business_id, request=request)
    except _ACTION_ERRORS as exc:
        raise _http(exc) from exc
    return success(_detail(db, admin, business_id), request_id=_rid(request))


@router.post("/{business_id}/risk-rating", response_model=None, dependencies=_WRITE_DEPS)
async def set_risk_rating(
    business_id: UUID,
    body: RiskRatingRequest,
    request: Request,
    response: Response,
    admin: Annotated[AdminUser, Depends(require_permission("business.review"))],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """200: the rating changed. 202: lowering a high rating, a
    ``business.risk_lower`` request now waits for a second admin."""
    try:
        approval = change_rating(
            db,
            actor=admin,
            business_id=business_id,
            rating=body.rating,
            reason=body.reason,
            request=request,
        )
    except _ACTION_ERRORS as exc:
        raise _http(exc) from exc
    if approval is not None:
        response.status_code = 202
        return success(_pending(db, approval, admin), request_id=_rid(request))
    return success(
        {"outcome": "done", "business": _detail(db, admin, business_id)},
        request_id=_rid(request),
    )


@router.post("/{business_id}/suspend", response_model=None, dependencies=_WRITE_DEPS)
async def suspend_business(
    business_id: UUID,
    body: SuspendRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("business.suspend"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """The business stops receiving at once; the account freeze at Anchor is
    queued. The owner's personal wallet is not touched."""
    try:
        BusinessComplianceService(db).suspend(
            admin, business_id, reason_code=body.reason_code, note=body.note, request=request
        )
    except _ACTION_ERRORS as exc:
        raise _http(exc) from exc
    return success(_detail(db, admin, business_id), request_id=_rid(request))


@router.post("/{business_id}/reactivate", response_model=None, dependencies=_WRITE_DEPS)
async def reactivate_business(
    business_id: UUID,
    body: NoteRequest,
    request: Request,
    response: Response,
    admin: Annotated[AdminUser, Depends(require_permission("business.suspend"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """200: the compliance hold is lifted (an owner who is suspended keeps the
    business suspended). 202: the reason it was suspended for needs a second
    admin (``business.reactivate``)."""
    try:
        approval = BusinessComplianceService(db).reactivate(
            admin, business_id, note=body.note, request=request
        )
    except _ACTION_ERRORS as exc:
        raise _http(exc) from exc
    if approval is not None:
        response.status_code = 202
        return success(_pending(db, approval, admin), request_id=_rid(request))
    return success(
        {"outcome": "done", "business": _detail(db, admin, business_id)},
        request_id=_rid(request),
    )


@router.post("/{business_id}/complete-review", response_model=None, dependencies=_WRITE_DEPS)
async def complete_review(
    business_id: UUID,
    body: NoteRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("business.approve"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Finish a periodic review, or the review of a change made after
    verification (``under_review`` goes back to ``active``). Screens again
    first. A business with a PEP officer also needs ``business.approve_pep``."""
    try:
        BusinessComplianceService(db).complete_review(
            admin, business_id, note=body.note, request=request
        )
    except _ACTION_ERRORS as exc:
        raise _http(exc) from exc
    return success(_detail(db, admin, business_id), request_id=_rid(request))
