"""GET /account/limits: the signed-in user's tier, limits and today's usage."""

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.api.deps import get_db, require_full_auth_gates
from app.core.limiter import limiter, per_user_or_ip
from app.db.models.user import User
from app.services.account_limits_service import AccountLimitsService
from app.utils.responses import success

router = APIRouter(prefix="/account", tags=["account"])


@router.get("/limits", response_model=None, status_code=200)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def get_account_limits(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    """Per-transfer and daily caps, today's usage, the max wallet balance and
    what unlocks the next tier. Read-only; the limits themselves are enforced by
    the money paths."""
    return success(
        AccountLimitsService(db).describe(user),
        request_id=getattr(request.state, "request_id", None),
    )
