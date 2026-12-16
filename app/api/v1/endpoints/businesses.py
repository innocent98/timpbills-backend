"""/businesses: open and manage a business profile (business plan 4.4, Task B3).

Receive only framework, every route behind ``business_enabled`` (403
``FEATURE_DISABLED`` while off) and the B1 eligibility gate. BVN, NIN and ID
numbers are write only: responses carry masks. The required document list
comes from Anchor's business client (the fake unless Adebayo says otherwise).
"""

from __future__ import annotations

import re
import uuid
from decimal import Decimal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy.orm import Session

from app.api.deps import get_db, require_full_auth_gates
from app.core.limiter import limiter, per_user_or_ip
from app.core.logger import log
from app.db.models._enums import BusinessStatus
from app.db.models.business import Business
from app.db.models.business_account import BusinessAccount
from app.db.models.business_document import MAX_DOCUMENT_BYTES
from app.db.models.user import User
from app.integrations.anchor.business import select_anchor_business_client
from app.integrations.anchor.errors import AnchorError
from app.schemas.business import BusinessCreate, BusinessUpdate, OfficerCreate, OfficerUpdate
from app.services.business_account_service import account_for
from app.services.business_kyb import BusinessKybService
from app.services.business_service import BusinessError, BusinessService
from app.utils.responses import success

router = APIRouter(prefix="/businesses", tags=["businesses"])


def _rid(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


def _http(exc: BusinessError) -> HTTPException:
    return HTTPException(
        status_code=exc.status,
        detail={"code": exc.code, "message": exc.message, "details": exc.details},
    )


def _service(
    db: Session = Depends(get_db),
    user: User = Depends(require_full_auth_gates),
) -> BusinessService:
    svc = BusinessService(db)
    try:
        svc.gate(user)
    except BusinessError as exc:
        raise _http(exc) from None
    return svc


async def _required_types(db: Session, b: Business) -> list[str]:
    try:
        docs = await select_anchor_business_client(db).list_required_documents(
            b.registration_type, b.date_of_registration
        )
    except AnchorError:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "BUSINESS_UNAVAILABLE",
                "message": "We cannot load this right now. Please try again shortly.",
            },
        ) from None
    return [d.type for d in docs]


async def _required_types_after_write(db: Session, b: Business) -> list[str] | None:
    """After a committed write, an Anchor outage must not hide that the write
    happened: the view comes back with ``required_documents: null`` and
    ``can_submit: false``, and the app loads the list again later."""
    try:
        return await _required_types(db, b)
    except HTTPException:
        return None


_DASH = re.compile(r"\s*[\u2013\u2014]\s*|\s+-\s+")


def _plain(text: str | None) -> str | None:
    """Anchor's descriptions go to customers: no dashes in user facing copy."""
    return _DASH.sub(", ", text).strip() if text else text


@router.post("", response_model=None, status_code=201)
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def create_business(
    request: Request,
    body: BusinessCreate,
    user: User = Depends(require_full_auth_gates),
    svc: BusinessService = Depends(_service),
    db: Session = Depends(get_db),
) -> dict:
    try:
        b = svc.create(user, body)
    except BusinessError as exc:
        raise _http(exc) from None
    return success(
        {"business": svc.view(b, await _required_types_after_write(db, b))},
        request_id=_rid(request),
    )


@router.get("/me", response_model=None)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def my_business(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    svc: BusinessService = Depends(_service),
    db: Session = Depends(get_db),
) -> dict:
    b = svc.current(user)
    data = svc.view(b, await _required_types(db, b)) if b is not None else None
    return success({"business": data}, request_id=_rid(request))


@router.patch("/{business_id}", response_model=None)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def update_business(
    request: Request,
    business_id: uuid.UUID,
    body: BusinessUpdate,
    user: User = Depends(require_full_auth_gates),
    svc: BusinessService = Depends(_service),
    db: Session = Depends(get_db),
) -> dict:
    try:
        b = svc.update(user, business_id, body)
    except BusinessError as exc:
        raise _http(exc) from None
    return success(
        {"business": svc.view(b, await _required_types_after_write(db, b))},
        request_id=_rid(request),
    )


@router.post("/{business_id}/officers", response_model=None, status_code=201)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def add_officer(
    request: Request,
    business_id: uuid.UUID,
    body: OfficerCreate,
    user: User = Depends(require_full_auth_gates),
    svc: BusinessService = Depends(_service),
) -> dict:
    try:
        o = svc.add_officer(user, business_id, body)
    except BusinessError as exc:
        raise _http(exc) from None
    return success({"officer": svc.officer_view(o, user.id)}, request_id=_rid(request))


@router.patch("/{business_id}/officers/{officer_id}", response_model=None)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def update_officer(
    request: Request,
    business_id: uuid.UUID,
    officer_id: uuid.UUID,
    body: OfficerUpdate,
    user: User = Depends(require_full_auth_gates),
    svc: BusinessService = Depends(_service),
) -> dict:
    try:
        o = svc.update_officer(user, business_id, officer_id, body)
    except BusinessError as exc:
        raise _http(exc) from None
    return success({"officer": svc.officer_view(o, user.id)}, request_id=_rid(request))


@router.delete("/{business_id}/officers/{officer_id}", response_model=None)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def remove_officer(
    request: Request,
    business_id: uuid.UUID,
    officer_id: uuid.UUID,
    user: User = Depends(require_full_auth_gates),
    svc: BusinessService = Depends(_service),
) -> dict:
    try:
        svc.remove_officer(user, business_id, officer_id)
    except BusinessError as exc:
        raise _http(exc) from None
    return success({"removed": True}, request_id=_rid(request))


@router.get("/{business_id}/required-documents", response_model=None)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def required_documents(
    request: Request,
    business_id: uuid.UUID,
    user: User = Depends(require_full_auth_gates),
    svc: BusinessService = Depends(_service),
    db: Session = Depends(get_db),
) -> dict:
    try:
        b = svc.owned(user, business_id)
    except BusinessError as exc:
        raise _http(exc) from None
    client = select_anchor_business_client(db)
    try:
        docs = await client.list_required_documents(b.registration_type, b.date_of_registration)
    except AnchorError:
        raise _http(
            BusinessError(
                "BUSINESS_UNAVAILABLE",
                503,
                "We cannot load this right now. Please try again shortly.",
            )
        ) from None
    uploaded = {d.doc_type for d in svc.documents(b)}
    items = [
        {
            "doc_type": d.type,
            "description": _plain(d.description),
            "input": "text" if d.type in ("RC_NUMBER", "BN_NUMBER", "TIN") else "file",
            "uploaded": d.type in uploaded,
        }
        for d in docs
    ]
    return success({"required_documents": items}, request_id=_rid(request))


@router.post("/{business_id}/documents", response_model=None, status_code=201)
@limiter.limit("20/minute", key_func=per_user_or_ip)
async def upload_document(
    request: Request,
    business_id: uuid.UUID,
    doc_type: str = Form(..., max_length=64),
    text_value: str | None = Form(default=None, max_length=64),
    file: UploadFile | None = File(default=None),
    user: User = Depends(require_full_auth_gates),
    svc: BusinessService = Depends(_service),
    db: Session = Depends(get_db),
) -> dict:
    """Multipart: ``doc_type`` plus either ``file`` (PDF, PNG or JPG, 10 MB at
    most) or ``text_value`` (RC, BN and TIN numbers)."""
    content: bytes | None = None
    if file is not None:
        # Read one byte past the cap so an oversized file is refused without
        # holding more than that in memory.
        content = await file.read(MAX_DOCUMENT_BYTES + 1)
    try:
        b = svc.owned(user, business_id)
        awaiting = b.status == BusinessStatus.awaiting_documents.value
        # While our partner waits for documents the service checks against
        # what it asked for, not the general list.
        required = [] if awaiting else await _required_types(db, b)
        doc = svc.upload_document(
            user,
            business_id,
            doc_type=doc_type,
            required_types=required,
            file=content,
            text=text_value,
        )
    except BusinessError as exc:
        raise _http(exc) from None
    view = svc.document_view(doc)
    if awaiting:
        # B4: send it on now. If Anchor is down the upload is kept and the
        # KYB sweeper sends it later; the customer has nothing to redo.
        try:
            await BusinessKybService(db, select_anchor_business_client(db)).apply_kyb_status(
                business_id
            )
        except Exception as exc:  # noqa: BLE001 (the upload is already kept)
            # Any failure here: the upload is committed, the sweeper sends it.
            db.rollback()
            log.warning(
                "business upload: send to Anchor deferred id=%s err=%s",
                business_id,
                type(exc).__name__,
            )
        db.refresh(doc)
        view = svc.document_view(doc)
    return success({"document": view}, request_id=_rid(request))


@router.post("/{business_id}/submit", response_model=None)
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def submit_business(
    request: Request,
    business_id: uuid.UUID,
    user: User = Depends(require_full_auth_gates),
    svc: BusinessService = Depends(_service),
    db: Session = Depends(get_db),
) -> dict:
    try:
        b = svc.owned(user, business_id)
        required = await _required_types(db, b)
        b = svc.submit(user, business_id, required)
    except BusinessError as exc:
        raise _http(exc) from None
    return success({"business": svc.view(b, required)}, request_id=_rid(request))


def _money(value: Decimal | None) -> str:
    return format(Decimal(value or 0).quantize(Decimal("0.01")), "f")


def account_view(account: BusinessAccount) -> dict:
    """Masked number only; the full number is never stored or returned."""
    return {
        "id": str(account.id),
        "account_number_masked": account.account_number_masked,
        "currency": "NGN",
        "balance": _money(account.balance),
        "status": account.status,
        "opened_at": account.created_at.isoformat() if account.created_at else None,
    }


@router.get("/{business_id}/account", response_model=None)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def business_account(
    request: Request,
    business_id: uuid.UUID,
    user: User = Depends(require_full_auth_gates),
    svc: BusinessService = Depends(_service),
    db: Session = Depends(get_db),
) -> dict:
    """The business's own account (Task B7): receive only, opened by the
    backend once the business is verified."""
    try:
        b = svc.owned(user, business_id)
    except BusinessError as exc:
        raise _http(exc) from None
    account = account_for(db, b.id)
    if account is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "BUSINESS_ACCOUNT_NOT_OPEN",
                "message": "Your business account is not open yet.",
            },
        )
    return success({"account": account_view(account)}, request_id=_rid(request))
