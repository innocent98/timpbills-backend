"""/bills/betting: fund a betting account from the wallet (Sogo)."""

from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import (
    ensure_service_enabled,
    get_betting_service,
    get_bill_service,
    get_db,
    get_idempotency_service,
    require_full_auth_gates,
    require_idempotency_key,
    require_pin_token,
    require_service_enabled,
    require_supported_app,
)
from app.api.v1.endpoints.bills import (
    ANCHOR_PURCHASE_ERRORS,
    _track_reference,
    _tx_in_flight,
    anchor_purchase_http_error,
    spend_locked_http_error,
)
from app.core.limiter import limiter, per_user_or_ip
from app.core.logger import log
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.schemas.betting import (
    BettingProviderView,
    BettingPurchaseRequest,
    BettingPurchaseResponse,
    BettingRecentView,
    BettingVerifyRequest,
    BettingVerifyResponse,
)
from app.services.betting_logos import betting_logo_url
from app.services.betting_service import (
    BettingAccountNotVerified,
    BettingLimitExceeded,
    BettingLockUnavailable,
    BettingProviderUnavailable,
    BettingPurchaseInProgress,
    BettingService,
    InvalidBettingAccount,
    UnknownBettingProvider,
)
from app.services.bill_service import BillService, PriceChanged
from app.services.idempotency_service import IdempotencyConflict, IdempotencyService
from app.services.wallet_service import InsufficientBalance, WalletSpendLocked
from app.utils.responses import success

router = APIRouter(prefix="/bills/betting", tags=["betting"])

_LIMIT_MESSAGES = {
    "min_amount": "The amount is below the minimum for this account.",
    "per_tx": "This is above the most you can fund in one go.",
    "daily_amount": "This would take you over your daily betting limit.",
    "daily_count": "You have reached your daily number of betting fundings.",
    "account_age": "Betting opens 24 hours after you join.",
    "underage": "Betting is for people aged 18 and over.",
    "dob_missing": "Add your date of birth to use betting.",
    "daily_total": "This would take you over your daily sending limit.",
}


def _rid(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


def _unavailable() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={
            "code": "BETTING_PROVIDER_UNAVAILABLE",
            "message": "Betting funding is temporarily unavailable. Try again shortly.",
        },
    )


def _unknown_provider() -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={
            "code": "UNKNOWN_BETTING_PROVIDER",
            "message": "This betting site is not available.",
        },
    )


def _invalid_account(exc: InvalidBettingAccount) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={"code": "BETTING_ACCOUNT_INVALID", "message": str(exc)},
    )


def _limit_error(exc: BettingLimitExceeded) -> HTTPException:
    details: dict = {"reason": exc.reason}
    if exc.limit is not None:
        details["limit"] = str(exc.limit.quantize(Decimal("1")))
    return HTTPException(
        status_code=422,
        detail={
            "code": "BETTING_LIMIT",
            "message": _LIMIT_MESSAGES.get(exc.reason, "This is above your betting limit."),
            "details": details,
        },
    )


@router.get("/providers", response_model=None)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def list_betting_providers(
    request: Request,
    user: User = Depends(require_service_enabled("betting")),
    svc: BettingService = Depends(get_betting_service),
):
    base = str(request.base_url)
    data = {
        "providers": [
            BettingProviderView(
                slug=p.slug,
                name=p.name,
                init=p.init,
                logo_url=betting_logo_url(p.slug, base),
            ).model_dump()
            for p in svc.list_providers()
        ]
    }
    return success(data, request_id=_rid(request))


@router.get("/config", response_model=None)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def betting_config(
    request: Request,
    user: User = Depends(require_service_enabled("betting")),
    svc: BettingService = Depends(get_betting_service),
):
    return success(svc.config(), request_id=_rid(request))


@router.post("/verify", response_model=None)
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def verify_betting_account(
    request: Request,
    body: BettingVerifyRequest,
    user: User = Depends(require_service_enabled("betting")),
    svc: BettingService = Depends(get_betting_service),
):
    try:
        v = await svc.verify_account(user, body.provider, body.account_id)
    except UnknownBettingProvider:
        raise _unknown_provider()
    except InvalidBettingAccount as exc:
        raise _invalid_account(exc)
    except BettingLimitExceeded as exc:
        raise _limit_error(exc)
    except BettingProviderUnavailable:
        raise _unavailable()
    out = BettingVerifyResponse(
        provider=v.provider,
        account_id=v.account_id,
        account_name=v.account_name,
        min_amount=str(v.min_amount.quantize(Decimal("1"))) if v.min_amount is not None else None,
    )
    return success(out.model_dump(mode="json"), request_id=_rid(request))


@router.get("/recent", response_model=None)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def recent_betting_accounts(
    request: Request,
    user: User = Depends(require_service_enabled("betting")),
    db: Session = Depends(get_db),
):
    """The last five distinct accounts this user funded (no new table: read from
    their own transactions)."""
    rows = (
        db.execute(
            select(Transaction.meta)
            .where(Transaction.user_id == user.id)
            .where(Transaction.type == TransactionType.betting_funding)
            .where(
                Transaction.status.in_(
                    [
                        TransactionStatus.pending,
                        TransactionStatus.processing,
                        TransactionStatus.success,
                    ]
                )
            )
            .order_by(Transaction.created_at.desc())
            .limit(50)
        )
        .scalars()
        .all()
    )
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for meta in rows:
        meta = meta or {}
        provider, account_id = meta.get("bet_provider"), meta.get("account_id")
        if not provider or not account_id or (provider, account_id) in seen:
            continue
        seen.add((provider, account_id))
        out.append(
            BettingRecentView(
                provider=provider,
                provider_name=str(meta.get("bet_provider_label") or provider),
                account_id=account_id,
                account_name=str(meta.get("account_name") or ""),
            ).model_dump()
        )
        if len(out) == 5:
            break
    return success({"recent": out}, request_id=_rid(request))


@router.post(
    "", response_model=None, status_code=200, dependencies=[Depends(require_supported_app)]
)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def fund_betting_account(
    request: Request,
    body: BettingPurchaseRequest,
    idem_key: str = Depends(require_idempotency_key),
    user: User = Depends(require_full_auth_gates),
    _pin_token: str = Depends(require_pin_token),
    bill_svc: BillService = Depends(get_bill_service),
    idem: IdempotencyService = Depends(get_idempotency_service),
):
    """Fund a betting account from the wallet. The account must have been
    verified in the last 15 minutes. The result is always ``processing`` first;
    the webhook (or the sweep) finishes it."""
    ensure_service_enabled("betting")

    req_hash = idem.hash_body(
        user_id=str(user.id),
        endpoint="/bills/betting",
        body=body.model_dump(mode="json"),
    )
    try:
        state, cached = await idem.lookup_or_acquire(
            user_id=str(user.id),
            key=idem_key,
            request_hash=req_hash,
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
            result = await bill_svc.purchase_betting(
                user=user,
                provider=body.provider,
                account_id=body.account_id,
                amount=body.amount,
                expected_amount=body.expected_amount,
            )
        except BettingPurchaseInProgress:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "BETTING_PURCHASE_IN_PROGRESS",
                    "message": "Another betting funding is in progress. Try again in a moment.",
                },
            )
        except BettingLockUnavailable:
            log.warning("betting purchase refused: lock unavailable")
            raise _unavailable()
        except UnknownBettingProvider:
            raise _unknown_provider()
        except InvalidBettingAccount as exc:
            raise _invalid_account(exc)
        except BettingAccountNotVerified:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "BETTING_ACCOUNT_NOT_VERIFIED",
                    "message": "Check the account again before you fund it.",
                },
            )
        except BettingLimitExceeded as exc:
            raise _limit_error(exc)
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
            BettingPurchaseResponse(
                reference=tx.reference,
                status=tx.status.value,
                amount=tx.amount,
                fee=tx.fee,
                provider_name=str(meta.get("bet_provider_label") or body.provider),
                account_id_masked=str(meta.get("account_id_masked") or ""),
                account_name=str(meta.get("account_name") or ""),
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
        # Unexpected failure: a debit may already be held, so keep the
        # in-flight key (same-key retry gets 409 TX_IN_FLIGHT, never a 2nd tx).
        raise
