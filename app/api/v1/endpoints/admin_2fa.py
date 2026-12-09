"""Admin two-factor: enrolment (token from the password step) and step-up.

Enrolment is reachable only with the ``enrol_token`` that ``POST /admin/login``
hands an admin who has no second factor yet; it is the only thing that token can
do. A successful confirm signs the admin in (session + cookies) and returns the
recovery codes once.
"""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy.orm import Session

from app.api.deps import (
    get_admin_session_store,
    get_db,
    get_redis,
    require_admin,
    require_admin_csrf,
)
from app.api.v1.endpoints.admin_auth import complete_login, raise_totp_error
from app.core.config import settings
from app.core.limiter import limiter
from app.db.models.admin_user import AdminUser
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_mfa_tokens import ENROL, AdminMfaTokens
from app.services.admin_session_store import AdminSessionStore
from app.services.admin_totp_service import AdminTotpError, AdminTotpService
from app.utils.responses import success

router = APIRouter(prefix="/admin", tags=["admin-2fa"])


class EnrolStartRequest(BaseModel):
    enrol_token: str = Field(min_length=10, max_length=200)


class EnrolConfirmRequest(EnrolStartRequest):
    code: str = Field(min_length=6, max_length=10)


class StepUpRequest(BaseModel):
    code: str | None = Field(default=None, max_length=20)
    recovery_code: str | None = Field(default=None, max_length=30)


async def _admin_for_enrol(db: Session, redis: Redis, token: str) -> AdminUser:
    admin_id = await AdminMfaTokens(redis).peek(ENROL, token)
    admin = db.get(AdminUser, UUID(admin_id)) if admin_id else None
    if admin is None:
        raise HTTPException(
            status_code=401,
            detail={
                "code": "ADMIN_2FA_ENROL_EXPIRED",
                "message": "Sign in again to set up two-factor.",
            },
        )
    if admin.is_active is False:
        raise HTTPException(
            status_code=403,
            detail={"code": "ADMIN_DISABLED", "message": "Admin account disabled"},
        )
    return admin


@router.post("/2fa/enrol/start", response_model=None)
@limiter.limit("10/minute")
async def admin_2fa_enrol_start(
    request: Request,
    body: EnrolStartRequest,
    db: Annotated[Session, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
):
    """Returns the secret and an ``otpauth://`` URI for the QR code. The secret is
    shown here once and never again (a second call makes a new one)."""
    admin = await _admin_for_enrol(db, redis, body.enrol_token)
    try:
        data = AdminTotpService(db).start_enrolment(admin)
    except AdminTotpError as exc:
        raise_totp_error(exc)
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.post("/2fa/enrol/confirm", response_model=None)
@limiter.limit("10/minute")
async def admin_2fa_enrol_confirm(
    request: Request,
    response: Response,
    body: EnrolConfirmRequest,
    db: Annotated[Session, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
    store: Annotated[AdminSessionStore, Depends(get_admin_session_store)],
):
    """Prove the first code. Signs the admin in and returns the 10 recovery codes
    (once; each works one time)."""
    admin = await _admin_for_enrol(db, redis, body.enrol_token)
    try:
        codes = AdminTotpService(db).confirm_enrolment(admin, body.code, request=request)
    except AdminTotpError as exc:
        raise_totp_error(exc)
    await AdminMfaTokens(redis).consume(ENROL, body.enrol_token)
    return await complete_login(
        admin, db=db, store=store, request=request, response=response, mfa="enrol",
        extra={"recovery_codes": codes},
    )


@router.post(
    "/2fa/step-up",
    response_model=None,
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
@limiter.limit("10/minute")
async def admin_2fa_step_up(
    request: Request,
    body: StepUpRequest,
    admin: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
    store: Annotated[AdminSessionStore, Depends(get_admin_session_store)],
    admin_session: Annotated[str | None, Cookie(alias=settings.ADMIN_SESSION_COOKIE_NAME)] = None,
):
    """Re-prove a code to unlock high-risk actions for 5 minutes (the actions
    answer 403 STEP_UP_REQUIRED until then)."""
    try:
        used = AdminTotpService(db).verify(
            admin, code=body.code, recovery_code=body.recovery_code, request=request
        )
    except AdminTotpError as exc:
        raise_totp_error(exc)
    now = store.now()
    await store.set_mfa_at(admin_session or "", now)
    AdminAuditService.record(
        db, actor=admin, action="admin.step_up", target_type="admin",
        target_id=str(admin.id), after={"via": used}, request=request,
    )
    db.commit()
    return success(
        {"step_up_valid_seconds": 300}, request_id=getattr(request.state, "request_id", None)
    )
