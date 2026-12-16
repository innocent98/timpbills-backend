"""/transfers/scan: the Timpbills QR (scan to pay).

Codes and requests only: paying a scanned code is ``POST /transfers/p2p`` with
the returned ``recipient_ref`` (no new money path; a request QR is claimed and
paid once there). Same router gates as /transfers. Plan:
docs/superpowers/plans/2026-12-10-scan-to-pay.md.
"""

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.api.deps import (
    get_db,
    get_p2p_recipient_service,
    require_full_auth_gates,
    require_supported_app,
)
from app.api.v1.endpoints.transfers import require_anchor_rollout
from app.core.limiter import limiter, per_user_or_ip
from app.db.models.user import User
from app.schemas.scan_to_pay import (
    BusinessIn,
    BusinessOut,
    MerchantCodeOut,
    ScanCodeOut,
    ScanRequestCodeIn,
    ScanRequestOut,
    ScanResolveIn,
    resolve_out,
)
from app.services.anchor_money_errors import (
    AmountTooLow,
    PaymentsUnavailable,
    PurchaseInFlight,
    SelfTransfer,
)
from app.services.p2p_errors import (
    AccountNotReady,
    LookupLimit,
    RecipientNotFound,
    p2p_money_http_error,
)
from app.services.p2p_recipient_service import P2PRecipientService
from app.services.qr_errors import QR_ERRORS, qr_http_error
from app.services.scan_to_pay_service import ScanToPayService
from app.utils.responses import success

router = APIRouter(
    prefix="/transfers/scan",
    tags=["scan to pay"],
    dependencies=[Depends(require_supported_app), Depends(require_anchor_rollout)],
)

_P2P_ERRORS = (
    AccountNotReady,
    AmountTooLow,
    LookupLimit,
    PaymentsUnavailable,
    PurchaseInFlight,
    RecipientNotFound,
    SelfTransfer,
)


def _svc(
    db: Session = Depends(get_db),
    recipients: P2PRecipientService = Depends(get_p2p_recipient_service),
) -> ScanToPayService:
    return ScanToPayService(db, recipients)


async def _run(request: Request, model, fn, *args):
    """Run a service call, map its errors once, wrap the body."""
    try:
        result = fn(*args)
        if hasattr(result, "__await__"):
            result = await result
    except QR_ERRORS as exc:
        raise qr_http_error(exc) from None
    except _P2P_ERRORS as exc:
        raise p2p_money_http_error(exc) from None
    data = model(**result).model_dump(mode="json")
    return success(data, request_id=getattr(request.state, "request_id", None))


# ── personal ───────────────────────────────────────────────────────────────


@router.get("/my-code", response_model=None)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def my_code(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    svc: ScanToPayService = Depends(_svc),
):
    """The caller's personal code. The same until it is reset."""
    return await _run(request, ScanCodeOut, svc.my_code, user)


@router.post("/my-code/reset", response_model=None)
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def reset_my_code(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    svc: ScanToPayService = Depends(_svc),
):
    """Kill the old personal code and return the new one (5 a day)."""
    return await _run(request, ScanCodeOut, svc.reset_my_code, user)


# ── business (individual sellers, behind qr_business_enabled) ──────────────


@router.get("/business", response_model=None)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def get_business(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    svc: ScanToPayService = Depends(_svc),
):
    return await _run(request, BusinessOut, svc.business, user)


@router.put("/business", response_model=None)
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def set_business(
    request: Request,
    body: BusinessIn,
    user: User = Depends(require_full_auth_gates),
    svc: ScanToPayService = Depends(_svc),
):
    """Set or change the business name (tier 2+, 5 changes a day)."""
    return await _run(request, BusinessOut, svc.set_business_name, user, body.name)


@router.delete("/business", response_model=None)
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def remove_business(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    svc: ScanToPayService = Depends(_svc),
):
    """Remove the business name; the business code stops working."""
    return await _run(request, BusinessOut, svc.remove_business, user)


@router.get("/business-code", response_model=None)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def business_code(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    svc: ScanToPayService = Depends(_svc),
):
    return await _run(request, ScanCodeOut, svc.business_code, user)


@router.post("/business-code/reset", response_model=None)
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def reset_business_code(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    svc: ScanToPayService = Depends(_svc),
):
    return await _run(request, ScanCodeOut, svc.reset_business_code, user)


# ── merchant (verified businesses, behind business_qr_enabled) ─────────────


@router.get("/merchant-code", response_model=None)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def merchant_code(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    svc: ScanToPayService = Depends(_svc),
):
    """The caller's verified business code. Pays the business account."""
    return await _run(request, MerchantCodeOut, svc.merchant_code, user)


@router.post("/merchant-code/reset", response_model=None)
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def reset_merchant_code(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    svc: ScanToPayService = Depends(_svc),
):
    """Kill the old merchant code and return the new one (5 a day)."""
    return await _run(request, MerchantCodeOut, svc.reset_merchant_code, user)


# ── request QRs ────────────────────────────────────────────────────────────


@router.post("/request-code", response_model=None)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def request_code(
    request: Request,
    body: ScanRequestCodeIn,
    user: User = Depends(require_full_auth_gates),
    svc: ScanToPayService = Depends(_svc),
):
    """A 15 minute request QR for a set amount, paid once."""

    def create():
        return svc.create_request(user, body.amount, business=body.business, merchant=body.merchant)

    return await _run(request, ScanRequestOut, create)


@router.get("/requests/{request_id}", response_model=None)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def get_request(
    request: Request,
    request_id: str,
    user: User = Depends(require_full_auth_gates),
    svc: ScanToPayService = Depends(_svc),
):
    """The requester's own request; poll it while the QR is on screen."""
    return await _run(request, ScanRequestOut, svc.get_request, user, request_id)


@router.post("/requests/{request_id}/cancel", response_model=None)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def cancel_request(
    request: Request,
    request_id: str,
    user: User = Depends(require_full_auth_gates),
    svc: ScanToPayService = Depends(_svc),
):
    return await _run(request, ScanRequestOut, svc.cancel_request, user, request_id)


# ── resolve ────────────────────────────────────────────────────────────────


@router.post("/resolve", response_model=None)
# Backstop only: the coded LOOKUP_LIMIT (shared with lookup) comes from Redis.
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def resolve(
    request: Request,
    body: ScanResolveIn,
    user: User = Depends(require_full_auth_gates),
    recipients: P2PRecipientService = Depends(get_p2p_recipient_service),
    svc: ScanToPayService = Depends(_svc),
):
    """A scanned code to a ``recipient_ref`` for ``POST /transfers/p2p``."""

    async def go():
        recipients.ensure_ready(user)
        return await svc.resolve(user, body.code)

    return await _run(request, resolve_out, go)
