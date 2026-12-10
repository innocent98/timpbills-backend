"""Customer step-up (N18): answer a 428 ``STEP_UP_REQUIRED`` with a Dojah face
check. See ``customer_step_up_service`` for the whole flow and its rules."""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.api.deps import get_db, require_full_auth_gates
from app.core.limiter import limiter, per_user_or_ip
from app.db.models.user import User
from app.integrations.dojah.step_up import StepUpProvider, get_step_up_provider
from app.schemas.customer_security import StepUpCompleteRequest
from app.services.customer_step_up_service import StepUpError, StepUpService
from app.utils.responses import success

router = APIRouter(prefix="/step-up", tags=["step-up"])


def _http(exc: StepUpError) -> HTTPException:
    detail: dict = {"code": exc.code, "message": exc.message}
    details = exc.details()
    if details:
        detail["details"] = details
    return HTTPException(status_code=exc.status, detail=detail)


@router.post("/{step_up_id}/start", response_model=None)
@limiter.limit("10/minute", key_func=per_user_or_ip)
def start_step_up(
    request: Request,
    step_up_id: str,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
    provider: StepUpProvider = Depends(get_step_up_provider),
):
    try:
        body = StepUpService(db, provider=provider).start(user, step_up_id)
    except StepUpError as exc:
        raise _http(exc) from None
    return success(body, request_id=getattr(request.state, "request_id", None))


@router.post("/{step_up_id}/complete", response_model=None)
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def complete_step_up(
    request: Request,
    step_up_id: str,
    body: StepUpCompleteRequest,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
    provider: StepUpProvider = Depends(get_step_up_provider),
):
    try:
        token = await StepUpService(db, provider=provider).complete(
            user, step_up_id, body.reference_id
        )
    except StepUpError as exc:
        raise _http(exc) from None
    return success(
        {"step_up_token": token, "header": "X-Step-Up-Token"},
        request_id=getattr(request.state, "request_id", None),
    )
