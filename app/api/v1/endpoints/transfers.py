"""/transfers: user to user transfers. Lookup here; send (Task 4) and money
requests (Task 7) add routes."""

from fastapi import APIRouter, Depends, Request

from app.api.deps import get_p2p_recipient_service, require_full_auth_gates
from app.core.config import settings
from app.core.limiter import limiter, per_user_or_ip
from app.db.models.user import User
from app.schemas.transfers import P2PLookupRequest, P2PLookupResponse
from app.services.anchor_money_errors import PaymentsUnavailable
from app.services.p2p_errors import (
    AccountNotReady,
    LookupLimit,
    RecipientNotFound,
    http_error,
)
from app.services.p2p_recipient_service import P2PRecipientService
from app.utils.responses import success

router = APIRouter(prefix="/transfers", tags=["transfers"])


@router.post("/p2p/lookup", response_model=None, status_code=200)
# Backstop only: the coded LOOKUP_LIMIT at 20 per minute comes from Redis.
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def lookup_recipient(
    request: Request,
    body: P2PLookupRequest,
    user: User = Depends(require_full_auth_gates),
    svc: P2PRecipientService = Depends(get_p2p_recipient_service),
):
    # Lookup keeps working with anchor_p2p_enabled off (Rollback); it needs
    # the Anchor rail itself.
    if not settings.ANCHOR_ENABLED:
        raise http_error(PaymentsUnavailable("anchor disabled"))
    try:
        svc.ensure_ready(user)
        result = await svc.lookup(user, body.type, body.value)
    except (AccountNotReady, RecipientNotFound, LookupLimit, PaymentsUnavailable) as exc:
        raise http_error(exc) from None
    data = P2PLookupResponse(**result).model_dump(mode="json")
    return success(data, request_id=getattr(request.state, "request_id", None))
