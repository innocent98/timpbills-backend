"""Admin AML reporting routes (AML plan 4.5, Task 11). All need ``aml.export``
(compliance and super admin) and every read is audited.

* ``GET /admin/aml/cases/{id}/str-export`` JSON STR package, or
  ``?format=html`` for a printable summary (fresh second factor: it carries
  the customer's details)
* ``POST /admin/aml/cases/{id}/str-filed`` records the goAML reference
* ``GET /admin/aml/reports/ctr?from=&to=`` movements of NGN 5,000,000 or more
* ``GET /admin/aml/reports/summary?month=YYYY-MM`` monthly management information
"""

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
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
from app.services.aml import management_report, str_export
from app.services.aml.case_service import CaseError, case_summary
from app.utils.responses import success

router = APIRouter(prefix="/admin/aml", tags=["admin-aml-reports"])

_WRITE_DEPS = [Depends(require_admin), Depends(require_admin_csrf)]
_Export = Annotated[AdminUser, Depends(require_permission("aml.export"))]
_Db = Annotated[Session, Depends(get_db)]
_NO_STORE = {"Cache-Control": "no-store"}


def _rid(request: Request):
    return getattr(request.state, "request_id", None)


def _http(exc: CaseError | str_export.ReportError) -> HTTPException:
    detail: dict = {"code": exc.code, "message": exc.message}
    if exc.details:
        detail["details"] = exc.details
    return HTTPException(status_code=exc.status, detail=detail)


class StrFiledRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    str_reference: str = Field(min_length=1, max_length=64)


@router.get("/cases/{case_id}/str-export", response_model=None)
async def str_export_route(
    case_id: str,
    request: Request,
    admin: _Export,
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
    db: _Db,
    format: Literal["json", "html"] = Query(default="json"),
):
    try:
        package = str_export.str_package(db, actor=admin, case_id=case_id, request=request)
        db.commit()
    except CaseError as exc:
        db.rollback()
        raise _http(exc) from None
    if format == "html":
        return HTMLResponse(
            str_export.render_html(package),
            # Every value is escaped by render_html; the CSP is a second wall:
            # no script, no network, inline style only.
            headers={
                **_NO_STORE,
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
                ),
            },
        )
    return success(package, request_id=_rid(request))


@router.post("/cases/{case_id}/str-filed", response_model=None, dependencies=_WRITE_DEPS)
async def str_filed_route(
    case_id: str,
    body: StrFiledRequest,
    request: Request,
    admin: _Export,
    db: _Db,
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
):
    try:
        case = str_export.record_str_filed(
            db, actor=admin, case_id=case_id, str_reference=body.str_reference, request=request
        )
        db.commit()
    except CaseError as exc:
        db.rollback()
        raise _http(exc) from None
    return success(case_summary(case), request_id=_rid(request))


@router.get("/reports/ctr", response_model=None)
async def ctr_route(
    request: Request,
    admin: _Export,
    db: _Db,
    date_from: date = Query(alias="from"),
    date_to: date = Query(alias="to"),
):
    try:
        data = str_export.ctr_rows(
            db, actor=admin, date_from=date_from, date_to=date_to, request=request
        )
        db.commit()
    except str_export.ReportError as exc:
        db.rollback()
        raise _http(exc) from None
    return success(data, request_id=_rid(request))


@router.get("/reports/summary", response_model=None)
async def summary_route(request: Request, admin: _Export, db: _Db, month: str = Query(...)):
    try:
        data = management_report.summary(db, actor=admin, month=month, request=request)
        db.commit()
    except str_export.ReportError as exc:
        db.rollback()
        raise _http(exc) from None
    return success(data, request_id=_rid(request))
