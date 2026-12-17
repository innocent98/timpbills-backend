import logging
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.api.deps import (
    get_db,
    get_idempotency_service,
    get_paystack_provider,
    get_transaction_service,
    get_virtual_account_service,
    get_wallet_service,
    require_full_auth_gates,
    require_idempotency_key,
    require_pin_token,
    require_supported_app,
)
from app.core.config import settings
from app.core.limiter import limiter, per_user_or_ip
from app.db.models._enums import TransactionStatus, TransactionType, WalletProvider
from app.db.models.payment import Payment, PaymentStatus
from app.db.models.user import User
from app.integrations.paystack.base import PaymentProvider
from app.integrations.paystack.errors import PaystackError
from app.schemas.virtual_account import (
    BankListItemResponse,
    ProvisionVirtualAccountRequest,
    VirtualAccountResponse,
)
from app.schemas.wallet import FundWalletRequest, FundWalletResponse, WalletResponse
from app.services.anchor_money_errors import (
    CARD_FUNDING_RETIRED_MESSAGE,
    PaymentsUnavailable,
)
from app.services.anchor_rollout import anchor_enabled_for, balance_moving, public_switch_on
from app.services.bank_out_gate import guard_bank_out
from app.services.idempotency_service import IdempotencyConflict, IdempotencyService
from app.services.transaction_service import TransactionService
from app.services.virtual_account_service import (
    KycRequired,
    VirtualAccountService,
    WalletOnAnchor,
)
from app.services.wallet_service import WalletService, live_cap_value
from app.utils.responses import success

log = logging.getLogger(__name__)

router = APIRouter(prefix="/wallet", tags=["wallet"])


def _bank_transfers_enabled(db: Session, user: User, provider: WalletProvider) -> bool:
    """L2: the app shows "To bank" only when this is true. An Anchor wallet and
    every bank-out switch on; absent settings read as off."""
    if provider is not WalletProvider.anchor:
        return False
    try:
        guard_bank_out(db, user)
    except PaymentsUnavailable:
        return False
    return True


@router.get("", response_model=None)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def get_wallet(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    svc: WalletService = Depends(get_wallet_service),
    db: Session = Depends(get_db),
):
    w = svc.get_or_create(user_id=user.id)
    on_hold = svc.notified_held_total(user_id=user.id)
    provider = w.provider.value
    public = public_switch_on(db)
    body = WalletResponse(
        balance=w.balance,
        # The tier's cap now, not the stored column (it lags until a credit).
        balance_cap=live_cap_value(user.kyc_level),
        provider=provider,
        # No Paystack money in once the new account is on for this user, even
        # before their account number is issued.
        card_funding_enabled=(
            w.provider is not WalletProvider.anchor and not anchor_enabled_for(db, user)
        ),
        frozen_until_bvn=(
            public and w.provider is WalletProvider.paystack and not balance_moving(db, user.id)
        ),
        bank_transfers_enabled=_bank_transfers_enabled(db, user, w.provider),
        spend_locked=bool(w.spend_locked),
        spend_locked_reason=(
            w.spend_locked_reason.value if w.spend_locked and w.spend_locked_reason else None
        ),
        # Only holds the customer was told about are shown, in both fields: a
        # silent hold (notify off) must not be inferable from balance minus
        # available (N5). Spending into it still gets the plain 402. Money in
        # savings pockets is not spendable either.
        available_balance=svc.available_balance(user_id=user.id, shown=True),
        amount_on_hold=on_hold,
        pockets_total=w.pockets_total or Decimal("0.00"),
        pockets_enabled=bool(settings.POCKETS_ENABLED and w.provider is WalletProvider.anchor),
    )
    return success(
        body.model_dump(mode="json"),
        request_id=getattr(request.state, "request_id", None),
    )


@router.post(
    "/fund", response_model=None, status_code=200, dependencies=[Depends(require_supported_app)]
)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def fund_wallet(
    request: Request,
    body: FundWalletRequest,
    idem_key: str = Depends(require_idempotency_key),
    user: User = Depends(require_full_auth_gates),
    pin_token: str = Depends(require_pin_token),
    tx_svc: TransactionService = Depends(get_transaction_service),
    wallet_svc: WalletService = Depends(get_wallet_service),
    idem: IdempotencyService = Depends(get_idempotency_service),
    paystack: PaymentProvider = Depends(get_paystack_provider),
    db: Session = Depends(get_db),
):
    """Initialize a Paystack card checkout to top up the wallet.

    Timpbills absorbs the Paystack card fee: the user is charged EXACTLY
    the amount they enter and their wallet is credited that same amount in
    full (funding is a cost center recovered via bill-payment margins, not
    a break-even pass-through). The webhook records Paystack's real fee for
    reporting without charging the user. See docs/sop/2026-09-15-absorb-
    paystack-card-funding-fee.md.
    """
    # L13: the public switch retires the card rail for everyone. Refused before
    # the idempotency slot, any Paystack call or any tx row exists. The Paystack
    # charge.success card branch is untouched (a checkout opened earlier closes).
    if public_switch_on(db):
        raise HTTPException(
            status_code=410,
            detail={
                "code": "CARD_FUNDING_RETIRED",
                "message": CARD_FUNDING_RETIRED_MESSAGE,
            },
        )

    # Minimum-amount gate. A pure validation failure must not consume an
    # idempotency slot, so this runs BEFORE lookup_or_acquire.
    if body.amount < settings.WALLET_MIN_FUND_NAIRA:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "AMOUNT_TOO_LOW",
                "message": f"Minimum funding amount is ₦{settings.WALLET_MIN_FUND_NAIRA:,}.",
            },
        )

    # L2: no card top up for an Anchor wallet, or for a user the new account is
    # on for. Refused before the idempotency slot, any Paystack call or any tx
    # row exists. A checkout opened earlier is still credited by the webhook.
    if (
        anchor_enabled_for(db, user)
        or wallet_svc.get_or_create(user_id=user.id).provider is WalletProvider.anchor
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "CARD_FUNDING_UNAVAILABLE",
                "message": (
                    "Card top up is not available on your account. Add money by "
                    "bank transfer to your Timpbills account number."
                ),
            },
        )

    req_hash = idem.hash_body(
        user_id=str(user.id),
        endpoint="/wallet/fund",
        body=body.model_dump(mode="json"),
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
        raise HTTPException(
            status_code=409,
            detail={
                "code": "TX_IN_FLIGHT",
                "message": "Transaction is still being processed; retry shortly",
            },
        )

    try:
        # Pre-flight KYC gate (S3C-P4b). Refuse the fund request before we
        # call Paystack if the credit would eventually overshoot the user's
        # balance cap. Without this, an over-cap amount would: call Paystack
        # → user pays → charge.success webhook tries to credit →
        # WalletService.credit raises KycCapExceeded → 422 + Paystack retries
        # until ops raises the tier — meanwhile the user's money sits at
        # Paystack's merchant balance. Short-circuiting here gives the mobile
        # client a clear error + a `remaining_headroom` to drive an "Upgrade
        # KYC" CTA.
        wallet_row = wallet_svc.get_or_create(user_id=user.id)
        # The live tier cap, the same one the charge.success credit re-reads. The
        # stored column lags until a credit lands (2026-12: a tier 1 wallet can
        # still say 300k when the cap is 200k), and passing here on a stale cap
        # would leave the user's money at Paystack behind a refused credit.
        cap = live_cap_value(user.kyc_level)
        projected = wallet_row.balance + body.amount
        if projected > cap:
            remaining = max(cap - wallet_row.balance, Decimal("0"))
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "KYC_LIMIT_EXCEEDED",
                    "message": (
                        "This amount would push your wallet past your tier cap. "
                        "Fund a smaller amount or upgrade your KYC tier."
                    ),
                    "details": {
                        "remaining_headroom": str(remaining),
                        "balance_cap": str(cap),
                    },
                },
            )

        # Timpbills absorbs the Paystack card fee: the user pays no fee and
        # is charged exactly the amount they entered.
        fee = Decimal("0.00")
        tx = tx_svc.create(
            user_id=user.id,
            type=TransactionType.wallet_funding,
            amount=body.amount,
            fee=fee,
        )

        gross_kobo = int(body.amount * 100)
        init = await paystack.initialize(
            amount_kobo=gross_kobo,
            email=user.email,
            reference=tx.reference,
            callback_url=settings.PAYSTACK_CALLBACK_URL,
            metadata={"transaction_id": str(tx.id), "user_id": str(user.id)},
        )

        payment = Payment(
            transaction_id=tx.id,
            provider="paystack",
            provider_reference=init.reference,
            status=PaymentStatus.pending,
        )
        tx_svc._db.add(payment)
        tx_svc.transition(tx, to_status=TransactionStatus.processing, reason="paystack_init")

        body_out = success(
            FundWalletResponse(
                reference=tx.reference,
                authorization_url=init.authorization_url,
                amount=body.amount,
                fee=fee,
            ).model_dump(mode="json"),
            request_id=getattr(request.state, "request_id", None),
        )

        await idem.store(
            user_id=str(user.id),
            key=idem_key,
            request_hash=req_hash,
            response_status=200,
            response_body=body_out,
        )
        return body_out
    except HTTPException:
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise
    except Exception:
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise


@router.post("/virtual-account", response_model=None, status_code=200)
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def provision_virtual_account(
    request: Request,
    body: ProvisionVirtualAccountRequest,
    user: User = Depends(require_full_auth_gates),
    va_svc: VirtualAccountService = Depends(get_virtual_account_service),
):
    # Not a money-move: no X-Pin-Token. Standard bearer auth only.
    try:
        va = await va_svc.provision(
            user=user,
            bvn=body.bvn,
            account_number=body.account_number,
            bank_code=body.bank_code,
            preferred_bank=body.preferred_bank,
        )
    except KycRequired:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "KYC_REQUIRED",
                "message": "Complete KYC tier 1 before setting up an account number.",
            },
        )
    except WalletOnAnchor:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "WALLET_ON_ANCHOR",
                "message": "Use your Timpbills account number to receive money.",
            },
        )
    except PaystackError as exc:
        # Our bank partner refused the request (bad preferred_bank, an account
        # the BVN does not own, a provider outage). Paystack's own wording is
        # operator-facing, so log it and hand the user something actionable.
        log.warning("dva.provision.provider_rejected user_id=%s reason=%s", user.id, exc)
        raise HTTPException(
            status_code=502,
            detail={
                "code": "PROVIDER_ERROR",
                "message": (
                    "We could not set up your account number right now. "
                    "Check that the account number and bank match your BVN, "
                    "then try again."
                ),
            },
        )
    out = VirtualAccountResponse(
        status=va.status.value,
        account_number=va.account_number,
        account_name=va.account_name,
        bank_name=va.bank_name,
        failure_reason=va.failure_reason,
    )
    return success(
        out.model_dump(mode="json"),
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/virtual-account", response_model=None)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def get_virtual_account(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    va_svc: VirtualAccountService = Depends(get_virtual_account_service),
    db: Session = Depends(get_db),
):
    # A Paystack account number is not shown once the new account is on. Money
    # already sent to it is still credited by the webhook.
    va = None if anchor_enabled_for(db, user) else va_svc.get_for_user(user_id=user.id)
    if va is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "NO_VIRTUAL_ACCOUNT", "message": "No account number set up yet."},
        )
    out = VirtualAccountResponse(
        status=va.status.value,
        account_number=va.account_number,
        account_name=va.account_name,
        bank_name=va.bank_name,
        failure_reason=va.failure_reason,
    )
    return success(
        out.model_dump(mode="json"),
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/banks", response_model=None)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def list_banks(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    paystack: PaymentProvider = Depends(get_paystack_provider),
):
    banks = await paystack.list_banks(country="nigeria")
    out = {
        "banks": [
            BankListItemResponse(name=b.name, slug=b.slug, code=b.code).model_dump(mode="json")
            for b in banks
        ]
    }
    return success(out, request_id=getattr(request.state, "request_id", None))
