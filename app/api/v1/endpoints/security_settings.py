"""Night Shield and Large amount check settings (N18).

``GET /account/security-settings`` and ``PATCH`` (only changed fields).
Strengthening takes effect at once and needs no PIN; weakening (off, a higher
amount, a narrower night window) needs ``X-Pin-Token`` and takes effect 12
hours later, shown in ``pending_change.effective_at``.
"""

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from redis.asyncio import Redis
from sqlalchemy.orm import Session

from app.api.deps import (
    get_current_token_claims,
    get_db,
    get_redis,
    require_full_auth_gates,
    require_pin_token,
)
from app.core.limiter import limiter, per_user_or_ip
from app.db.models.user import User
from app.schemas.customer_security import SecuritySettingsPatch
from app.services.customer_security_settings import (
    InvalidSecuritySettings,
    ProtectionNeedsBvn,
    SecuritySettingsService,
    WeakeningNeedsPin,
)
from app.utils.responses import success

router = APIRouter(prefix="/account", tags=["security-settings"])


@router.get("/security-settings", response_model=None)
def get_security_settings(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    body = SecuritySettingsService(db).view(user.id)
    return success(body, request_id=getattr(request.state, "request_id", None))


@router.patch("/security-settings", response_model=None)
@limiter.limit("20/minute", key_func=per_user_or_ip)
async def patch_security_settings(
    request: Request,
    body: SecuritySettingsPatch,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
    claims: dict = Depends(get_current_token_claims),
    redis: Redis = Depends(get_redis),
    x_pin_token: str | None = Header(default=None, alias="X-Pin-Token"),
):
    changes = body.model_dump(exclude_unset=True, exclude_none=True)
    svc = SecuritySettingsService(db)
    try:
        try:
            view = svc.update(user.id, changes, pin_ok=False)
        except WeakeningNeedsPin:
            # Same checks as every PIN-gated money route (missing, expired,
            # wrong user, first payment after a biometric sign in).
            await require_pin_token(x_pin_token=x_pin_token, user=user, claims=claims, redis=redis)
            view = svc.update(user.id, changes, pin_ok=True)
    except InvalidSecuritySettings as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_SECURITY_SETTINGS", "message": str(exc)},
        ) from None
    except ProtectionNeedsBvn:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "PROTECTION_NEEDS_BVN",
                "message": "Verify your BVN first. The check matches your face to your BVN photo.",
            },
        ) from None
    return success(view, request_id=getattr(request.state, "request_id", None))
