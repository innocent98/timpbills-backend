"""/bills/epin: recharge card packs (airtime ePIN, Sogo) and the exam PIN tab
(WAEC, delegated unchanged to the VTPass education purchase)."""

from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import (
    enabled_services,
    ensure_service_enabled,
    get_bill_service,
    get_db,
    get_epin_service,
    get_idempotency_service,
    require_full_auth_gates,
    require_idempotency_key,
    require_pin_token,
    require_supported_app,
)
from app.api.v1.endpoints.bills import (
    ANCHOR_PURCHASE_ERRORS,
    _track_reference,
    _tx_in_flight,
    anchor_purchase_http_error,
    purchase_education,
    spend_locked_http_error,
)
from app.core.limiter import limiter, per_user_or_ip
from app.core.logger import log
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.schemas.bills import EducationPurchaseRequest
from app.schemas.epin import EpinPurchaseRequest, EpinPurchaseResponse
from app.services.bill_service import EDUCATION_MAX_QUANTITY, BillService, PriceChanged
from app.services.epin_service import (
    EpinLimitExceeded,
    EpinLockUnavailable,
    EpinOutOfStock,
    EpinPackStore,
    EpinProviderUnavailable,
    EpinPurchaseInProgress,
    EpinService,
    InvalidEpinRequest,
)
from app.services.idempotency_service import IdempotencyConflict, IdempotencyService
from app.services.wallet_service import InsufficientBalance, WalletSpendLocked
from app.utils.responses import success

router = APIRouter(prefix="/bills/epin", tags=["epin"])

_LIMIT_MESSAGES = {
    "per_tx": "This is above the most you can buy in one order.",
    "daily_amount": "This would take you over your daily recharge card limit.",
    "daily_count": "You have reached your daily number of recharge card orders.",
    "account_age": "Recharge cards open 24 hours after you join.",
}
_EXAM_SERVICES = ("waec", "waec-registration")  # JAMB needs a profile check: not on this screen


def _rid(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


def _unavailable() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={
            "code": "EPIN_PROVIDER_UNAVAILABLE",
            "message": "Recharge cards are temporarily unavailable. Try again shortly.",
        },
    )


@router.get("/catalog", response_model=None)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def epin_catalog(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    epin: EpinService = Depends(get_epin_service),
    bill_svc: BillService = Depends(get_bill_service),
):
    """The ePIN screen: an ``airtime`` tab (Sogo, packs of 10 cards, delivered as
    an image) and an ``exam`` tab (WAEC, PINs as text). A tab whose service is
    off, or whose provider cannot answer, is left out and named in
    ``unavailable``."""
    tabs: list[dict] = []
    unavailable: list[str] = []
    live = enabled_services()
    if "epin" in live:
        try:
            tabs.append(await epin.airtime_tab())
        except EpinProviderUnavailable:
            unavailable.append("airtime")
    if "waec" in live:
        try:
            products, _ = await bill_svc.list_education_products("waec")
            tabs.append(
                {
                    "id": "exam",
                    "label": "Exam PIN",
                    "delivery": "text",
                    "items": [
                        {
                            "id": f"{sid}:{v.variation_code}",
                            "name": v.name,
                            "price": str(v.price_ngn.quantize(Decimal("0.01"))),
                            "max_qty": EDUCATION_MAX_QUANTITY[sid],
                        }
                        for sid, v in products
                        if sid in _EXAM_SERVICES
                    ],
                    "min_qty": 1,
                    "max_qty": 5,
                }
            )
        except Exception as exc:  # noqa: BLE001 - the airtime tab must still load
            log.warning("epin catalog: exam tab unavailable err=%s", type(exc).__name__)
            unavailable.append("exam")
    return success({"tabs": tabs, "unavailable": unavailable}, request_id=_rid(request))


@router.post(
    "", response_model=None, status_code=200, dependencies=[Depends(require_supported_app)]
)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def buy_epin(
    request: Request,
    body: EpinPurchaseRequest,
    idem_key: str = Depends(require_idempotency_key),
    user: User = Depends(require_full_auth_gates),
    _pin_token: str = Depends(require_pin_token),
    bill_svc: BillService = Depends(get_bill_service),
    idem: IdempotencyService = Depends(get_idempotency_service),
):
    """Buy from the ePIN screen. The response never carries card data (it is
    cached for idempotent replay); the packs are fetched from the image
    endpoint once ``packs_status`` on the transaction is ``delivered``."""
    if body.tab == "exam":
        return await _buy_exam(request, body, idem_key, user, _pin_token, bill_svc, idem)
    ensure_service_enabled("epin")

    req_hash = idem.hash_body(
        user_id=str(user.id), endpoint="/bills/epin", body=body.model_dump(mode="json")
    )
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
        raise await _tx_in_flight(idem, user, idem_key)
    _track_reference(bill_svc, idem, user, idem_key)

    try:
        try:
            result = await bill_svc.purchase_epin(
                user=user,
                network=body.network or "",
                denomination=body.value or 0,
                quantity=body.quantity,
                expected_amount=body.expected_amount,
            )
        except InvalidEpinRequest as exc:
            raise HTTPException(
                status_code=422, detail={"code": "INVALID_EPIN_REQUEST", "message": str(exc)}
            )
        except EpinPurchaseInProgress:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "EPIN_PURCHASE_IN_PROGRESS",
                    "message": "Another recharge card order is in progress. Try again in a moment.",
                },
            )
        except EpinLockUnavailable:
            log.warning("epin purchase refused: lock unavailable")
            raise _unavailable()
        except EpinProviderUnavailable:
            raise _unavailable()
        except EpinOutOfStock:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "EPIN_OUT_OF_STOCK",
                    "message": "That card value is out of stock. Try a smaller pack or another value.",
                },
            )
        except EpinLimitExceeded as exc:
            details: dict = {"reason": exc.reason}
            if exc.limit is not None:
                details["limit"] = str(exc.limit.quantize(Decimal("1")))
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "EPIN_LIMIT",
                    "message": _LIMIT_MESSAGES.get(exc.reason, "This is above your limit."),
                    "details": details,
                },
            )
        except PriceChanged as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "PRICE_CHANGED",
                    "message": "The total has changed. Please review it.",
                    "details": {
                        "current_amount": str(exc.current_amount.quantize(Decimal("0.01")))
                    },
                },
            )
        except WalletSpendLocked as exc:
            raise spend_locked_http_error(exc)
        except InsufficientBalance:
            raise HTTPException(
                status_code=402,
                detail={
                    "code": "INSUFFICIENT_BALANCE",
                    "message": "Wallet balance is not enough for this purchase",
                },
            )

        tx = result.tx
        meta = tx.meta or {}
        body_out = success(
            EpinPurchaseResponse(
                reference=tx.reference,
                status=tx.status.value,
                total=tx.amount,
                title=str(meta.get("title") or "Recharge cards"),
                quantity=int(meta.get("quantity") or body.quantity),
            ).model_dump(mode="json"),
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
    except ANCHOR_PURCHASE_ERRORS as exc:
        raise await anchor_purchase_http_error(exc, idem, user, idem_key)
    except HTTPException:
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise
    except Exception:
        # A debit may already be held: keep the in-flight key (same-key retry
        # gets 409 TX_IN_FLIGHT, never a second order).
        raise


async def _buy_exam(request, body, idem_key, user, pin_token, bill_svc, idem):
    """The exam tab is the existing WAEC purchase, unchanged: same flag, limits,
    idempotency and errors. Only the request and response are reshaped."""
    service_id, _, variation_code = (body.item_id or "").partition(":")
    if service_id not in _EXAM_SERVICES:
        raise HTTPException(
            status_code=400,
            detail={"code": "UNKNOWN_EDUCATION_PRODUCT", "message": "Unknown exam product"},
        )
    try:
        edu_body = EducationPurchaseRequest(
            service_id=service_id,
            variation_code=variation_code,
            quantity=body.quantity,
            expected_amount=body.expected_amount,
        )
    except ValidationError:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_EPIN_REQUEST",
                "message": "Check the exam product and quantity.",
            },
        )
    out = await purchase_education(
        request=request,
        body=edu_body,
        idem_key=idem_key,
        user=user,
        _pin_token=pin_token,
        bill_svc=bill_svc,
        idem=idem,
    )
    data = out["data"]
    label = "WAEC registration" if service_id == "waec-registration" else "WAEC"
    return success(
        EpinPurchaseResponse(
            reference=data["reference"],
            status=data["status"],
            total=Decimal(str(data["amount"])),
            title=f"{label} PIN x{data['quantity']}",
            quantity=int(data["quantity"]),
        ).model_dump(mode="json"),
        request_id=_rid(request),
    )


@router.get("/{reference}/packs/{index}/image", response_model=None)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def epin_pack_image(
    request: Request,
    reference: str,
    index: int,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    """The image of one pack, decrypted on the fly. Owner only: anyone else, an
    unfinished order or an unknown index is the same 404 (no existence leak).
    No PIN is asked for: the bearer token is the gate (N10). Never cached."""
    tx = db.execute(
        select(Transaction).where(
            Transaction.reference == reference,
            Transaction.user_id == UUID(str(user.id)),
            Transaction.type == TransactionType.epin,
            Transaction.status == TransactionStatus.success,
        )
    ).scalar_one_or_none()
    found = EpinPackStore(db).read_pack(tx, index) if tx is not None and 0 <= index <= 9 else None
    if found is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "Not found"})
    content_type, data = found
    return Response(
        content=data,
        media_type=content_type,
        headers={
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'inline; filename="recharge-pack-{index + 1}"',
        },
    )
