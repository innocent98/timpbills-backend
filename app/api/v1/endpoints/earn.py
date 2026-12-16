"""/earn: the user's Earn tab (plan section 8).

``GET /earn`` is the whole screen: pot totals, cashback rule lines generated
from ``cashback_rules``, the referral strip and the weekly tasks (C4).
``POST /earn/tasks/{task_id}/claim`` puts a done task's reward into the pot.

``POST /earn/move`` pays everything accrued in the pot into the wallet as one
``reward`` transaction. Idempotent on ``Idempotency-Key``: a replay returns the
first answer, and a second key after the pot is empty gets ``EARN_NOTHING_TO_MOVE``.
No PIN: the money only moves into the user's own balance.
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.api.deps import (
    get_db,
    get_idempotency_service,
    require_full_auth_gates,
    require_idempotency_key,
    require_supported_app,
)
from app.core.limiter import limiter, per_user_or_ip
from app.db.models.user import User
from app.services.earn_program import EarnProgram, TaskError, earn_view
from app.services.earn_service import EarnService, MoveRetry, NothingToMove
from app.services.idempotency_service import IdempotencyConflict, IdempotencyService
from app.services.wallet_service import KycCapExceeded
from app.utils.responses import success

router = APIRouter(prefix="/earn", tags=["earn"])


def _rid(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


@router.post("/move", response_model=None, dependencies=[Depends(require_supported_app)])
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def move_earnings(
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
    idem: IdempotencyService = Depends(get_idempotency_service),
):
    req_hash = idem.hash_body(user_id=str(user.id), endpoint="/earn/move", body={})
    try:
        state, cached = await idem.lookup_or_acquire(
            user_id=str(user.id), key=idem_key, request_hash=req_hash
        )
    except IdempotencyConflict:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "IDEMPOTENCY_CONFLICT",
                "message": "Idempotency key reused with different request",
            },
        )
    if state == "hit":
        assert cached is not None
        return cached[1]
    if state == "in_flight":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "EARN_MOVE_IN_PROGRESS",
                "message": "Your earnings are already moving. Check your balance in a moment.",
            },
        )

    try:
        try:
            result = EarnService(db).move(user.id)
        except NothingToMove:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "EARN_NOTHING_TO_MOVE",
                    "message": "You have no earnings to move yet.",
                },
            )
        except KycCapExceeded:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "EARN_WALLET_CAP",
                    "message": (
                        "This would take your balance above your account limit. "
                        "Upgrade your account to move your earnings."
                    ),
                },
            )
        except MoveRetry:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "EARN_MOVE_RETRY",
                    "message": "We could not move your earnings just now. Please try again.",
                },
            )
        tx = result.tx
        body_out = success(
            {
                "reference": tx.reference,
                "status": tx.status.value,
                "amount": f"{result.amount:.2f}",
                "count": result.count,
                "moved": {k: f"{v:.2f}" for k, v in result.by_bucket.items()},
            },
            request_id=_rid(request),
        )
        await idem.store(
            user_id=str(user.id),
            key=idem_key,
            request_hash=req_hash,
            response_status=200,
            response_body=body_out,
        )
        return body_out
    except Exception:
        # Safe to release on any fault: a failed move wrote nothing, and a move
        # that committed leaves an empty pot, so a retry gets EARN_NOTHING_TO_MOVE.
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise


@router.get("", response_model=None)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def get_earn(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    return success(earn_view(db, user), request_id=_rid(request))


@router.post(
    "/tasks/{task_id}/claim", response_model=None, dependencies=[Depends(require_supported_app)]
)
@limiter.limit("20/minute", key_func=per_user_or_ip)
async def claim_task(
    request: Request,
    task_id: str,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    try:
        row = EarnProgram(db).claim(user, task_id)
    except TaskError as exc:
        raise HTTPException(
            status_code=exc.status, detail={"code": exc.code, "message": exc.message}
        )
    pot = EarnService(db).pot(user.id)
    return success(
        {
            "task_id": task_id,
            "reward": f"{row.amount:.2f}",
            "state": "claimed",
            "week": row.period_key,
            "totals": {k: f"{v:.2f}" for k, v in pot.items()},
        },
        request_id=_rid(request),
    )
