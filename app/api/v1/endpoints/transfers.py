"""/transfers: user to user transfers. Lookup and send here; money requests
(Task 7) add routes."""

from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from app.api.deps import (
    get_anchor_money_service,
    get_bank_suggest_service,
    get_bank_transfer_lookup_service,
    get_db,
    get_idempotency_service,
    get_money_request_service,
    get_p2p_recipient_service,
    get_redis,
    get_wallet_service,
    require_full_auth_gates,
    require_idempotency_key,
    require_pin_token,
    require_supported_app,
)
from app.core.limiter import limiter, per_user_or_ip
from app.core.logger import log
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.schemas.bank_transfers import (
    BankOut,
    BankPreviewRequest,
    BankPreviewResponse,
    BankResolveRequest,
    BankRouteResponse,
    BankSendRequest,
    BankSendResponse,
    BankSuggestRequest,
    BankSuggestResponse,
    TimpbillsRouteResponse,
)
from app.schemas.money_requests import MoneyRequestCreate, MoneyRequestOut
from app.schemas.transfer_reports import ReportRequest, ReportResponse
from app.schemas.transfers import (
    P2PLookupRequest,
    P2PLookupResponse,
    P2PSendRequest,
    P2PSendResponse,
    RecentRecipientsResponse,
)
from app.services.anchor_bank_transfer_service import BankOutcome, bank_failed_error
from app.services.anchor_money_errors import (
    AccountFrozen,
    AmountTooLow,
    LimitExceeded,
    PaymentsUnavailable,
    PurchaseInFlight,
    RequestNotOpen,
    SelfTransfer,
)
from app.services.anchor_money_service import AnchorMoneyService, P2POutcome
from app.services.anchor_rollout import anchor_enabled_for
from app.services.bank_logos import bank_logo_url
from app.services.bank_out_gate import guard_bank_out
from app.services.bank_suggest_service import BankSuggestService
from app.services.bank_transfer_fee_service import BankTransferFeeService
from app.services.bank_transfer_lookup_service import BankTransferLookupService
from app.services.business_payment_service import business_payment_service_for
from app.services.frequent_banks_service import (
    DEFAULT_LIMIT as DEFAULT_FREQUENT_LIMIT,
)
from app.services.frequent_banks_service import (
    MAX_LIMIT as MAX_FREQUENT_LIMIT,
)
from app.services.frequent_banks_service import frequent_banks
from app.services.idempotency_service import IdempotencyConflict, IdempotencyService
from app.services.money_request_service import (
    CannotRequestSelf,
    MoneyRequestService,
    RequestLimit,
    RequestNotFound,
    request_http_error,
)
from app.services.narration import NarrationTooLong, NoteTooLong, clean_narration
from app.services.notification_service import (
    notify_money_request_declined,
    notify_money_request_received,
)
from app.services.outbound_limit_service import MIN_TRANSFER, OutboundLimitService
from app.services.p2p_errors import (
    AccountNotReady,
    BankAccountNotFound,
    BankNotSupported,
    BeneficiaryExpired,
    FeeChanged,
    LookupLimit,
    RecipientCannotReceive,
    RecipientExpired,
    RecipientNotFound,
    http_error,
    p2p_failed_error,
    p2p_money_http_error,
)
from app.services.p2p_recipient_service import P2PRecipientService
from app.services.qr_errors import QR_ERRORS, qr_http_error
from app.services.recent_recipients_service import RecentRecipientsService
from app.services.scan_to_pay_service import (
    BIZ_CLAIM,
    QR_SOURCES,
    SOURCE_REQUEST,
    QrRequestLedger,
)
from app.services.transfer_report_service import (
    ReportAlreadyOpen,
    ReportTargetNotFound,
    TransferReportService,
    already_open_error,
    note_too_long_error,
    request_not_found_error,
)
from app.services.wallet_service import InsufficientBalance, WalletService, WalletSpendLocked
from app.utils.responses import success


def require_anchor_rollout(
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
) -> None:
    """Phase 7 L2: a user outside the rollout sees today's 503 on every
    transfers route (the Paystack app has no transfers)."""
    if not anchor_enabled_for(db, user):
        raise http_error(PaymentsUnavailable("anchor disabled"))


router = APIRouter(
    prefix="/transfers",
    tags=["transfers"],
    dependencies=[Depends(require_supported_app), Depends(require_anchor_rollout)],
)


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
    # the Anchor rail itself (gated per user by require_anchor_rollout).
    try:
        svc.ensure_ready(user)
        result = await svc.lookup(user, body.type, body.value)
    except (AccountNotReady, RecipientNotFound, LookupLimit, PaymentsUnavailable) as exc:
        raise http_error(exc) from None
    data = P2PLookupResponse(**result).model_dump(mode="json")
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.get("/p2p/recents", response_model=None, status_code=200)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def recent_recipients(
    request: Request,
    limit: int = Query(default=10, ge=1, le=50),
    user: User = Depends(require_full_auth_gates),
    svc: P2PRecipientService = Depends(get_p2p_recipient_service),
    db: Session = Depends(get_db),
):
    """The caller's own recent Timpbills recipients, newest first, one per
    person. Each ``recipient_ref`` works for ``POST /transfers/p2p`` without a
    fresh lookup (valid 10 minutes, bound to the caller)."""
    rows = RecentRecipientsService(db, svc).recent(user, limit)
    data = RecentRecipientsResponse(recipients=rows).model_dump(mode="json")
    return success(data, request_id=getattr(request.state, "request_id", None))


BANK_LOOKUP_ERRORS = (
    AccountNotReady,
    BankAccountNotFound,
    BankNotSupported,
    LookupLimit,
    PaymentsUnavailable,
)


def _bank_lookup_gate(db: Session, p2p: P2PRecipientService, user: User) -> None:
    """Gate of the bank list and resolve: the phase 5 lookup gate plus the
    bank-out setting (default off). Raises a domain error."""
    guard_bank_out(db, user, include_money_out=False)
    p2p.ensure_ready(user)


@router.get("/banks", response_model=None, status_code=200)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def list_banks(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    svc: BankTransferLookupService = Depends(get_bank_transfer_lookup_service),
    p2p: P2PRecipientService = Depends(get_p2p_recipient_service),
    db: Session = Depends(get_db),
):
    try:
        _bank_lookup_gate(db, p2p, user)
        banks = await svc.banks()
    except BANK_LOOKUP_ERRORS as exc:
        raise http_error(exc) from None
    base = str(request.base_url)
    data = [
        BankOut(**b, logo_url=bank_logo_url(b["code"], base)).model_dump(mode="json") for b in banks
    ]
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.get("/banks/frequent", response_model=None, status_code=200)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def frequent_banks_endpoint(
    request: Request,
    limit: int = Query(DEFAULT_FREQUENT_LIMIT, ge=1, le=MAX_FREQUENT_LIMIT),
    user: User = Depends(require_full_auth_gates),
    svc: BankTransferLookupService = Depends(get_bank_transfer_lookup_service),
    p2p: P2PRecipientService = Depends(get_p2p_recipient_service),
    db: Session = Depends(get_db),
):
    """The caller's own most used banks, from their own bank transfers, for the
    top of "Select bank". Same gate as the bank list; empty when they have none."""
    try:
        _bank_lookup_gate(db, p2p, user)
        banks = await svc.banks()
    except BANK_LOOKUP_ERRORS as exc:
        raise http_error(exc) from None
    base = str(request.base_url)
    rows = [
        {**b, "logo_url": bank_logo_url(b["code"], base)}
        for b in frequent_banks(db, user.id, banks, limit)
    ]
    return success({"banks": rows}, request_id=getattr(request.state, "request_id", None))


@router.post("/bank/resolve", response_model=None, status_code=200)
# Backstop only: the coded LOOKUP_LIMIT at 20 per minute comes from Redis.
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def resolve_bank_account(
    request: Request,
    body: BankResolveRequest,
    user: User = Depends(require_full_auth_gates),
    svc: BankTransferLookupService = Depends(get_bank_transfer_lookup_service),
    p2p: P2PRecipientService = Depends(get_p2p_recipient_service),
    db: Session = Depends(get_db),
):
    """Name enquiry for a bank account, no PIN. A Timpbills account number
    answers with the free P2P route; anything else with a beneficiary_ref."""
    try:
        _bank_lookup_gate(db, p2p, user)
        result = await svc.resolve(user, body.bank_code, body.account_number)
    except SelfTransfer as exc:
        raise p2p_money_http_error(exc) from None
    except BANK_LOOKUP_ERRORS as exc:
        raise http_error(exc) from None
    if result["route"] == "timpbills":
        data = TimpbillsRouteResponse(**result).model_dump(mode="json")
    else:
        logo = bank_logo_url(body.bank_code, str(request.base_url))
        data = BankRouteResponse(**result, logo_url=logo).model_dump(mode="json")
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.post("/bank/suggest", response_model=None, status_code=200)
# Backstop only: the coded LOOKUP_LIMIT at 5 per minute comes from Redis.
@limiter.limit("10/minute", key_func=per_user_or_ip)
async def suggest_banks(
    request: Request,
    body: BankSuggestRequest,
    user: User = Depends(require_full_auth_gates),
    svc: BankSuggestService = Depends(get_bank_suggest_service),
    p2p: P2PRecipientService = Depends(get_p2p_recipient_service),
    db: Session = Depends(get_db),
):
    """Which banks a typed account number answers at, with the holder's name.
    A POST so the number stays out of access logs. Off by default."""
    try:
        _bank_lookup_gate(db, p2p, user)
        enabled = svc.enabled()
        rows = await svc.suggest(user, body.account_number) if enabled else []
    except BANK_LOOKUP_ERRORS as exc:
        raise http_error(exc) from None
    base = str(request.base_url)
    data = BankSuggestResponse(
        enabled=enabled,
        suggestions=[{**r, "logo_url": bank_logo_url(r["bank_code"], base)} for r in rows],
    ).model_dump(mode="json", exclude_none=True)
    return success(data, request_id=getattr(request.state, "request_id", None))


BANK_PREVIEW_ERRORS = (
    PaymentsUnavailable,
    AccountNotReady,
    AccountFrozen,
    BeneficiaryExpired,
    WalletSpendLocked,
    AmountTooLow,
    LimitExceeded,
    InsufficientBalance,
)


@router.post("/bank/preview", response_model=None, status_code=200)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def preview_bank_transfer(
    request: Request,
    body: BankPreviewRequest,
    user: User = Depends(require_full_auth_gates),
    lookup: BankTransferLookupService = Depends(get_bank_transfer_lookup_service),
    p2p: P2PRecipientService = Depends(get_p2p_recipient_service),
    wallets: WalletService = Depends(get_wallet_service),
    db: Session = Depends(get_db),
):
    """What a bank transfer would cost, with the send's own limit and balance
    checks so the app can show an error before the PIN. Moves nothing."""
    amount = body.amount.quantize(Decimal("0.01"))
    try:
        guard_bank_out(db, user)
        acct = db.query(AnchorAccount.status).filter(AnchorAccount.user_id == user.id).first()
        if acct is not None and acct[0] == AnchorAccountStatus.frozen:
            raise AccountFrozen()
        p2p.ensure_ready(user)
        lookup.read_beneficiary_ref(body.beneficiary_ref, user.id)
        wallets.raise_if_spend_locked(user_id=user.id)
        if amount < MIN_TRANSFER:
            raise AmountTooLow()
        OutboundLimitService(db).check(user, amount)
        quote = BankTransferFeeService(db).quote(user, amount)
        wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
        if wallet is None or wallets.available_balance(user_id=user.id) < quote.total:
            raise InsufficientBalance()
    except BANK_PREVIEW_ERRORS as exc:
        raise p2p_money_http_error(exc) from None
    data = BankPreviewResponse(**quote.as_preview()).model_dump(mode="json")
    return success(data, request_id=getattr(request.state, "request_id", None))


async def _tx_in_flight_error(idem: IdempotencyService, user: User, idem_key: str) -> HTTPException:
    """409 TX_IN_FLIGHT, with the reference when the sentinel knows it."""
    http = p2p_money_http_error(PurchaseInFlight())
    try:
        reference = await idem.in_flight_reference(user_id=str(user.id), key=idem_key)
    except RedisError:
        reference = None
    if reference:
        http.detail["details"] = {"reference": reference}  # type: ignore[index]
    return http


MAX_RAW_NARRATION_CHARS = 2000

P2P_SEND_ERRORS = (
    PaymentsUnavailable,
    NarrationTooLong,
    SelfTransfer,
    AccountNotReady,
    AccountFrozen,
    RecipientNotFound,
    RecipientExpired,
    PurchaseInFlight,
    WalletSpendLocked,
    AmountTooLow,
    LimitExceeded,
    InsufficientBalance,
    RequestNotOpen,
    RecipientCannotReceive,
)


def _set_category(db: Session, tx: Transaction, category: str | None) -> None:
    """Record what the sender said the money was for. Metadata only: it is set
    after the money moved and a failure here must never undo or hide the send."""
    if category is None:
        return
    try:
        tx.category = category
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        log.warning("transfer category not saved")


def _send_body(tx: Transaction) -> dict:
    meta = tx.meta or {}
    return P2PSendResponse(
        reference=tx.reference,
        status=tx.status.value,
        amount=tx.amount,
        recipient_name=str(meta.get("recipient_name", "")),
        narration=meta.get("narration"),
        created_at=tx.created_at,
    ).model_dump(mode="json")


@router.post("/p2p", response_model=None, status_code=200)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def send_p2p(
    request: Request,
    body: P2PSendRequest,
    idem_key: str = Depends(require_idempotency_key),
    user: User = Depends(require_full_auth_gates),
    _pin_token: str = Depends(require_pin_token),
    svc: P2PRecipientService = Depends(get_p2p_recipient_service),
    money: AnchorMoneyService = Depends(get_anchor_money_service),
    idem: IdempotencyService = Depends(get_idempotency_service),
    db: Session = Depends(get_db),
    redis=Depends(get_redis),
):
    """Send money to a Timpbills user. The recipient comes only from the signed
    ``recipient_ref`` of a lookup. A merchant ref (``biz``) pays a verified
    business's own account instead (business plan 4.6); nothing else differs
    for the payer. A replay of the same key returns the cached
    response, except that a cached ``pending`` is refreshed from the current
    sender transaction status."""
    rid = getattr(request.state, "request_id", None)
    try:
        if body.narration is not None and len(body.narration) > MAX_RAW_NARRATION_CHARS:
            raise NarrationTooLong()  # reject before cleaning: bounds the work
        note = clean_narration(body.narration)
    except NarrationTooLong as exc:
        raise p2p_money_http_error(exc) from None
    amount = body.amount.quantize(Decimal("0.01"))

    req_hash = idem.hash_body(
        user_id=str(user.id),
        endpoint="/transfers/p2p",
        body={"recipient_ref": body.recipient_ref, "amount": str(amount), "narration": note},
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
        ) from None
    if state == "hit":
        assert cached is not None
        return _refresh_pending(db, cached[1])
    if state == "in_flight":
        raise await _tx_in_flight_error(idem, user, idem_key)

    try:
        recipient_id, qr = svc.read_ref_claims(body.recipient_ref, user.id)
        # Scan to pay: a request QR is claimed for this payer and its exact
        # amount before any money moves, and paid once (QrRequestLedger).
        qr_request_id = _qr_request_id(qr)
        ledger = QrRequestLedger(db)
        if qr_request_id is not None:
            ledger.claim(qr_request_id, payer_id=user.id, recipient_id=recipient_id, amount=amount)
        merchant = bool(qr.get(BIZ_CLAIM))
        try:
            if merchant:
                # The ref's recipient is the business id: only this branch
                # reads it, and it never reaches a person's wallet.
                result = await business_payment_service_for(db, redis).pay(
                    payer_id=user.id,
                    business_id=recipient_id,
                    amount=amount,
                    narration=note,
                    idem_key=idem_key,
                    qr_request_id=qr_request_id,
                )
            else:
                result = await money.send_p2p(
                    sender_id=user.id,
                    recipient_id=recipient_id,
                    amount=amount,
                    narration=note,
                    idem_key=idem_key,
                )
        except P2P_SEND_ERRORS:
            if qr_request_id is not None:  # nothing was created: free the request
                ledger.release(qr_request_id, user.id)
            raise
        if result.outcome is P2POutcome.failed:
            if qr_request_id is not None:
                _qr_record(db, ledger, qr_request_id, user.id, result.tx_reference)
            raise p2p_failed_error(result.code)
        tx = db.query(Transaction).filter(Transaction.reference == result.tx_reference).one()
        if qr_request_id is not None:
            _qr_record(db, ledger, qr_request_id, user.id, tx.reference)
        if not merchant:  # a merchant payment sets its own meta.source
            _set_qr_source(db, tx, qr)
        _set_category(db, tx, body.category)
        body_out = success(_send_body(tx), request_id=rid)
        await idem.store(
            user_id=str(user.id),
            key=idem_key,
            request_hash=req_hash,
            response_status=200,
            response_body=body_out,
        )
        return body_out
    except P2P_SEND_ERRORS as exc:
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise p2p_money_http_error(exc) from None
    except QR_ERRORS as exc:
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise qr_http_error(exc) from None
    except HTTPException:
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise
    except Exception:
        # Unexpected: money may be held; keep the sentinel (same-key retry
        # gets 409 TX_IN_FLIGHT, never a second send). A claimed request QR
        # stays claimed; QrRequestLedger.settle links or frees it later.
        raise


def _qr_request_id(qr: dict) -> UUID | None:
    if qr.get("src") != SOURCE_REQUEST:
        return None
    try:
        return UUID(str(qr.get("qrr")))
    except ValueError:
        raise RecipientExpired() from None  # a signed ref never gets here


def _qr_record(
    db: Session, ledger: QrRequestLedger, request_id: UUID, payer_id: UUID, reference: str | None
) -> None:
    """Link the send to the request (paid, still paying, or freed if it
    failed). Never fails the send: a missed link is found by settle."""
    try:
        tx = (
            db.query(Transaction).filter(Transaction.reference == reference).first()
            if reference
            else None
        )
        if tx is None:
            ledger.release(request_id, payer_id)
        else:
            ledger.record(request_id, payer_id, tx)
    except Exception:  # noqa: BLE001
        db.rollback()
        log.error("qr request link failed request=%s", request_id)


def _set_qr_source(db: Session, tx: Transaction, qr: dict) -> None:
    """S10: ``meta.source`` (and ``meta.qr_request_id``) on a scan payment.
    Metadata only, set after the money moved; never fails the send."""
    source = qr.get("src")
    if source not in QR_SOURCES:
        return
    try:
        meta = dict(tx.meta or {})
        meta["source"] = source
        if source == SOURCE_REQUEST and qr.get("qrr"):
            meta["qr_request_id"] = str(qr["qrr"])
        tx.meta = meta
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        log.warning("transfer source not saved")


def _refresh_pending(db: Session, cached_body: dict) -> dict:
    """A cached ``pending`` may have resolved since: return the sender
    transaction's current status."""
    data = cached_body.get("data") or {}
    if data.get("status") != "pending":
        return cached_body
    tx = db.query(Transaction).filter(Transaction.reference == data.get("reference")).first()
    if tx is None or tx.status.value == "pending":
        return cached_body
    return {**cached_body, "data": {**data, "status": tx.status.value}}


BANK_SEND_ERRORS = (
    *P2P_SEND_ERRORS,
    BeneficiaryExpired,
    FeeChanged,
)


def _bank_send_body(tx: Transaction) -> dict:
    meta = tx.meta or {}
    fee = Decimal(str(meta.get("fee", "0.00")))
    duty = Decimal(str(meta.get("stamp_duty", "0.00")))
    return BankSendResponse(
        reference=tx.reference,
        status=tx.status.value,
        amount=tx.amount,
        fee=fee,
        stamp_duty=duty,
        total=tx.amount + fee + duty,
        recipient_name=str(meta.get("account_name", "")),
        bank_name=str(meta.get("bank_name", "")),
        narration=meta.get("narration"),
        created_at=tx.created_at,
    ).model_dump(mode="json")


def _refresh_bank(db: Session, cached_body: dict) -> dict:
    """A cached ``processing`` or ``pending`` may have settled since: return the
    transaction's current status (L22)."""
    data = cached_body.get("data") or {}
    if data.get("status") not in ("pending", "processing"):
        return cached_body
    tx = db.query(Transaction).filter(Transaction.reference == data.get("reference")).first()
    if tx is None or tx.status.value == data.get("status"):
        return cached_body
    return {**cached_body, "data": {**data, "status": tx.status.value}}


# A failed send whose ₦10 fee already left (it comes back by a refund row a
# moment later) must not claim "No money left your account".
FEE_TAKEN_DECLINED_MESSAGE = (
    "This transfer could not go through. Any fee taken will be returned to your balance."
)


def _fee_was_taken(db: Session, tx_reference: str | None) -> bool:
    if not tx_reference:
        return False
    tx = db.query(Transaction).filter(Transaction.reference == tx_reference).first()
    fee_ref = (tx.meta or {}).get("fee_reference") if tx is not None else None
    if not fee_ref:
        return False
    fee_tx = db.query(Transaction).filter(Transaction.reference == fee_ref).first()
    if fee_tx is None:
        return False
    if fee_tx.status in (
        TransactionStatus.pending,  # outcome unknown: a late fee may still land (sweep refunds it)
        TransactionStatus.processing,
        TransactionStatus.success,
    ):
        return True
    refunds = (
        db.query(Transaction)
        .filter(
            Transaction.user_id == fee_tx.user_id,
            Transaction.type == TransactionType.refund,
            Transaction.created_at >= fee_tx.created_at,
        )
        .all()
    )
    return any((r.meta or {}).get("original_reference") == fee_ref for r in refunds)


def _bank_failed_http(db: Session, result) -> HTTPException:
    err = bank_failed_error(result.code)
    detail = err.detail
    if (
        isinstance(detail, dict)
        and "No money left your account" in str(detail.get("message", ""))
        and _fee_was_taken(db, result.tx_reference)
    ):
        err.detail = {**detail, "message": FEE_TAKEN_DECLINED_MESSAGE}
    return err


@router.post("/bank", response_model=None, status_code=200)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def send_bank_transfer(
    request: Request,
    body: BankSendRequest,
    idem_key: str = Depends(require_idempotency_key),
    user: User = Depends(require_full_auth_gates),
    _pin_token: str = Depends(require_pin_token),
    lookup: BankTransferLookupService = Depends(get_bank_transfer_lookup_service),
    money: AnchorMoneyService = Depends(get_anchor_money_service),
    idem: IdempotencyService = Depends(get_idempotency_service),
    db: Session = Depends(get_db),
):
    """Send naira to a bank account by NIP. The account comes only from the
    signed ``beneficiary_ref`` of a resolve. 200 ``processing`` means Anchor
    accepted it and the final state arrives by push; 200 ``pending`` means the
    outcome is not known yet. A replay of the same key returns the current
    status of that transfer."""
    rid = getattr(request.state, "request_id", None)
    try:
        if body.narration is not None and len(body.narration) > MAX_RAW_NARRATION_CHARS:
            raise NarrationTooLong()  # reject before cleaning: bounds the work
        note = clean_narration(body.narration)
    except NarrationTooLong as exc:
        raise p2p_money_http_error(exc) from None
    amount = body.amount.quantize(Decimal("0.01"))
    expected_fee = body.expected_fee.quantize(Decimal("0.01"))

    req_hash = idem.hash_body(
        user_id=str(user.id),
        endpoint="/transfers/bank",
        body={
            "beneficiary_ref": body.beneficiary_ref,
            "amount": str(amount),
            "narration": note,
            "expected_fee": str(expected_fee),
        },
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
        ) from None
    if state == "hit":
        assert cached is not None
        return _refresh_bank(db, cached[1])
    if state == "in_flight":
        raise await _tx_in_flight_error(idem, user, idem_key)

    try:
        guard_bank_out(db, user)  # same order as preview: a switched-off gate wins over a stale ref
        beneficiary = lookup.read_beneficiary_ref(body.beneficiary_ref, user.id)
        result = await money.send_bank_transfer(
            user_id=user.id,
            beneficiary=beneficiary,
            amount=amount,
            narration=note,
            expected_fee=expected_fee,
            idem_key=idem_key,
        )
        if result.outcome is BankOutcome.failed:
            raise _bank_failed_http(db, result)
        tx = db.query(Transaction).filter(Transaction.reference == result.tx_reference).one()
        _set_category(db, tx, body.category)
        body_out = success(_bank_send_body(tx), request_id=rid)
        await idem.store(
            user_id=str(user.id),
            key=idem_key,
            request_hash=req_hash,
            response_status=200,
            response_body=body_out,
        )
        return body_out
    except BANK_SEND_ERRORS as exc:
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise p2p_money_http_error(exc) from None
    except HTTPException:
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise
    except Exception:
        # Unexpected: money may be held; keep the sentinel (same-key retry
        # gets 409 TX_IN_FLIGHT, never a second send).
        raise


# ── money requests (L17 to L19) ────────────────────────────────────────────


def _request_errors(exc: Exception) -> HTTPException:
    if isinstance(exc, RequestNotFound | RequestLimit | CannotRequestSelf):
        return request_http_error(exc)
    return p2p_money_http_error(exc)


REQUEST_CREATE_ERRORS = (
    *P2P_SEND_ERRORS,
    RequestLimit,
    CannotRequestSelf,
    RequestNotFound,
)


async def _idem_acquire(idem: IdempotencyService, user: User, idem_key: str, endpoint: str, body):
    req_hash = idem.hash_body(user_id=str(user.id), endpoint=endpoint, body=body)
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
        ) from None
    return req_hash, state, cached


@router.post("/requests", response_model=None, status_code=201)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def create_money_request(
    request: Request,
    body: MoneyRequestCreate,
    idem_key: str = Depends(require_idempotency_key),
    user: User = Depends(require_full_auth_gates),
    svc: MoneyRequestService = Depends(get_money_request_service),
    recipients: P2PRecipientService = Depends(get_p2p_recipient_service),
    money: AnchorMoneyService = Depends(get_anchor_money_service),
    idem: IdempotencyService = Depends(get_idempotency_service),
    db: Session = Depends(get_db),
):
    """Ask a Timpbills user (from a lookup ``recipient_ref``) to pay you. No
    money moves, so no PIN token."""
    rid = getattr(request.state, "request_id", None)
    try:
        if body.narration is not None and len(body.narration) > MAX_RAW_NARRATION_CHARS:
            raise NarrationTooLong()
        note = clean_narration(body.narration)
        money.guard_p2p_enabled(user)
    except (NarrationTooLong, PaymentsUnavailable) as exc:
        raise p2p_money_http_error(exc) from None
    amount = body.amount.quantize(Decimal("0.01"))
    req_hash, state, cached = await _idem_acquire(
        idem,
        user,
        idem_key,
        "/transfers/requests",
        {"recipient_ref": body.recipient_ref, "amount": str(amount), "narration": note},
    )
    if state == "hit":
        assert cached is not None
        return cached[1]
    if state == "in_flight":
        raise await _tx_in_flight_error(idem, user, idem_key)

    try:
        req = await svc.create(user, recipients, body.recipient_ref, amount, note)
        out = success(
            MoneyRequestOut(**svc.view(req, user.id)).model_dump(mode="json"), request_id=rid
        )
        await idem.store(
            user_id=str(user.id),
            key=idem_key,
            request_hash=req_hash,
            response_status=201,
            response_body=out,
        )
    except REQUEST_CREATE_ERRORS as exc:
        db.rollback()
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise _request_errors(exc) from None
    except HTTPException:
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise
    notify_money_request_received(db, req.id)
    return out


@router.get("/requests", response_model=None, status_code=200)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def list_money_requests(
    request: Request,
    direction: Literal["incoming", "outgoing"] = "incoming",
    status: Literal["pending", "paid", "declined", "cancelled", "expired"] | None = None,
    user: User = Depends(require_full_auth_gates),
    svc: MoneyRequestService = Depends(get_money_request_service),
):
    rows = svc.list(user, direction, status)
    data = [MoneyRequestOut(**r).model_dump(mode="json") for r in rows]
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.post("/requests/{request_id}/pay", response_model=None, status_code=200)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def pay_money_request(
    request_id: str,
    request: Request,
    idem_key: str = Depends(require_idempotency_key),
    user: User = Depends(require_full_auth_gates),
    _pin_token: str = Depends(require_pin_token),
    svc: MoneyRequestService = Depends(get_money_request_service),
    money: AnchorMoneyService = Depends(get_anchor_money_service),
    idem: IdempotencyService = Depends(get_idempotency_service),
    db: Session = Depends(get_db),
):
    """Pay a request addressed to you, through the same ``send_p2p`` as a
    normal transfer (limits, locks, in-flight guard, over-cap rule)."""
    rid = getattr(request.state, "request_id", None)
    user_id = user.id
    try:
        money.guard_p2p_enabled(user)
    except PaymentsUnavailable as exc:
        raise p2p_money_http_error(exc) from None
    req_hash, state, cached = await _idem_acquire(
        idem, user, idem_key, f"/transfers/requests/{request_id}/pay", {}
    )
    if state == "hit":
        assert cached is not None
        return _refresh_pending(db, cached[1])
    if state == "in_flight":
        raise await _tx_in_flight_error(idem, user, idem_key)

    try:
        req = svc.lock_for_payment(user, request_id)  # commits: no lock held
        result = await money.send_p2p(
            sender_id=user_id,
            recipient_id=req.requester_id,
            amount=Decimal(req.amount),
            narration=req.narration,
            idem_key=idem_key,
            request_id=req.id,
        )
        if result.outcome is P2POutcome.failed:
            raise p2p_failed_error(result.code)
        tx = db.query(Transaction).filter(Transaction.reference == result.tx_reference).one()
        body_out = success(_send_body(tx), request_id=rid)
        await idem.store(
            user_id=str(user.id),
            key=idem_key,
            request_hash=req_hash,
            response_status=200,
            response_body=body_out,
        )
        return body_out
    except (*P2P_SEND_ERRORS, RequestNotFound) as exc:
        db.rollback()  # release the request row lock
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise _request_errors(exc) from None
    except HTTPException:
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise


async def _resolve_request(
    request: Request, user: User, db: Session, action, request_id: str, svc, *, notify
):
    try:
        req = action(user, request_id)
    except (RequestNotFound, RequestNotOpen, PurchaseInFlight) as exc:
        db.rollback()
        raise _request_errors(exc) from None
    if notify is not None:
        notify(db, req.id)
    data = MoneyRequestOut(**svc.view(req, user.id)).model_dump(mode="json")
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.post("/requests/{request_id}/decline", response_model=None, status_code=200)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def decline_money_request(
    request_id: str,
    request: Request,
    user: User = Depends(require_full_auth_gates),
    svc: MoneyRequestService = Depends(get_money_request_service),
    db: Session = Depends(get_db),
):
    """Payee only. Only from pending, else 409 REQUEST_NOT_OPEN."""
    return await _resolve_request(
        request, user, db, svc.decline, request_id, svc, notify=notify_money_request_declined
    )


@router.post("/requests/{request_id}/cancel", response_model=None, status_code=200)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def cancel_money_request(
    request_id: str,
    request: Request,
    user: User = Depends(require_full_auth_gates),
    svc: MoneyRequestService = Depends(get_money_request_service),
    db: Session = Depends(get_db),
):
    """Requester only. Only from pending, else 409 REQUEST_NOT_OPEN. No push."""
    return await _resolve_request(request, user, db, svc.cancel, request_id, svc, notify=None)


@router.post("/requests/{request_id}/report", response_model=None, status_code=201)
@limiter.limit("5/hour", key_func=per_user_or_ip)
async def report_money_request(
    request_id: str,
    request: Request,
    body: ReportRequest,
    user: User = Depends(require_full_auth_gates),
    db: Session = Depends(get_db),
):
    """Report a money request. Only the payee (the person asked to pay) may;
    the requester gets the same 404 as a stranger. Moves nothing."""
    try:
        report = TransferReportService(db).report_request(user, request_id, body.reason, body.note)
    except ReportTargetNotFound:
        raise request_not_found_error() from None
    except ReportAlreadyOpen:
        raise already_open_error() from None
    except NoteTooLong:
        raise note_too_long_error() from None
    data = ReportResponse(id=str(report.id), status=report.status.value).model_dump(mode="json")
    return success(data, request_id=getattr(request.state, "request_id", None))
