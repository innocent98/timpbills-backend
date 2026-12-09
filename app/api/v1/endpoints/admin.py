"""Admin-only endpoints — Sprint 5 BE-52.

v1 surface is intentionally minimal: a single manual-refund trigger
that ops can hit on a stuck/disputed transaction. Sprint 8 builds the
full admin dashboard UI on top of this and any sibling endpoints we
add here.

Auth model: every route under /admin requires `require_admin`, which
authenticates via an opaque session cookie backed by Redis and resolves
the acting `AdminUser` from the `admin_users` table. No/expired session
→ 401; a disabled admin row → 403. Write endpoints additionally carry
`require_admin_csrf` for a double-submit CSRF check (cookie value echoed
in `X-CSRF-Token`).
"""
import enum
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api._filters import parse_enum_or_400
from app.api.deps import (
    get_auth_service,
    get_bill_service,
    get_db,
    get_paystack_provider,
    get_token_store,
    get_vtpass_provider,
    require_admin,
    require_admin_csrf,
    require_permission,
)
from app.db.models._enums import (
    BookStatus,
    MigrationStatus,
    NipStatus,
    TransactionStatus,
    TransactionType,
    TransferReportStatus,
)
from app.db.models.admin_user import AdminUser
from app.db.models.anchor_account import AnchorAccountStatus
from app.db.models.anchor_balance_drift import DriftStatus
from app.db.models.notification_log import (
    NotificationChannel,
    NotificationLogStatus,
)
from app.db.models.transaction import Transaction
from app.db.models.transaction_event import TransactionEvent
from app.db.models.user import KycLevel, User
from app.integrations.paystack.base import PaymentProvider
from app.integrations.vtpass.base import BillProvider
from app.schemas.admin_user_update import AdminUserUpdateRequest
from app.schemas.transfer_reports import ResolveReportRequest
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_permissions import has_permission
from app.services.admin_service import AdminService
from app.services.auth_service import AuthService
from app.services.bill_service import BillService
from app.services.gift_card_service import SOGO_TX_TYPES
from app.services.refund_router import credit_refund_ex
from app.services.token_store import TokenStore
from app.utils.responses import success

# Maps the stable ValueError codes AdminService.update_user raises onto HTTP
# status. Pydantic validation errors (bad email shape, extra key, name too
# short) already surface as 422 VALIDATION_ERROR via the global handler.
_UPDATE_USER_ERROR_STATUS = {
    "NO_FIELDS": 400,
    "USER_NOT_FOUND": 404,
    "EMAIL_ALREADY_IN_USE": 409,
    "PHONE_ALREADY_IN_USE": 409,
    "INVALID_PHONE": 422,
}

_UPDATE_USER_ERROR_MESSAGE = {
    "NO_FIELDS": "No fields to update.",
    "USER_NOT_FOUND": "User not found",
    "EMAIL_ALREADY_IN_USE": "That email is already in use by another account.",
    "PHONE_ALREADY_IN_USE": "That phone number is already in use by another account.",
    "INVALID_PHONE": "Enter a valid Nigerian phone number.",
}

router = APIRouter(prefix="/admin", tags=["admin"])


class RefundStatusFilter(str, enum.Enum):
    """UI-facing refund status vocabulary for the ``GET /admin/refunds`` filter.

    Refund status is DERIVED (the service maps the refund row's raw DB enum
    onto these three), so the filter validates against this set — passing a
    raw DB enum like ``success`` is a 400 ``INVALID_FILTER``. Reused through
    ``parse_enum_or_400`` so the bad-filter error shape matches Tasks 9/10.
    """

    pending = "pending"
    processed = "processed"
    failed = "failed"


class ManualRefundRequest(BaseModel):
    """Body for `POST /admin/refunds/{reference}/trigger`.

    `reason` is mandatory — every admin write logs an audit row in
    `transaction_events` with this string + the actor admin id, so
    downstream review can reconstruct why a refund was forced. We
    cap the length so a runaway log injection can't bloat the
    audit table.
    """

    reason: str = Field(min_length=3, max_length=500)
    # Override for a tx that is not `failed` (e.g. `success` but the provider
    # confirms nothing was delivered). Needs a reason of at least 20 chars.
    allow_non_failed: bool = False


# Statuses where a manual refund needs the explicit override. Statuses that
# already belong to a refund (refund_pending, refunded, refund_failed) and
# `failed` pass through; a repeat trigger stays an idempotent no-op.
_REFUND_NEEDS_OVERRIDE = (
    TransactionStatus.success,
    TransactionStatus.pending,
    TransactionStatus.processing,
)
_NON_FAILED_REASON_MIN = 20



_CONTACT_KEYS = frozenset({"email", "phone", "user_email"})


def _hide_contact_details(admin: AdminUser, data):
    """Null the customer's email and phone for roles that lack ``users.view``.

    ``tx.view`` and ``anchor.view`` are broader than ``users.view`` (finance
    holds the first two only), so the payloads they unlock must not carry
    contact details the role is not allowed to see on the user pages. Keys
    stay in the body, set to null, so the response shape never changes.
    """
    if has_permission(admin.role, "users.view"):
        return data
    if isinstance(data, dict):
        return {
            k: (None if k in _CONTACT_KEYS else _hide_contact_details(admin, v))
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [_hide_contact_details(admin, v) for v in data]
    return data

@router.post(
    "/refunds/{reference}/trigger",
    response_model=None,
    # require_admin is listed first (and re-declared as a param below for
    # the actor row) so authentication resolves BEFORE the CSRF check:
    # FastAPI solves route-level dependencies ahead of path-operation
    # parameter dependencies, so an unauthenticated POST must hit
    # require_admin's 401 ADMIN_AUTH_REQUIRED rather than CSRF's 403.
    # The dependency cache dedupes require_admin to a single resolution.
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def admin_trigger_refund(
    reference: str,
    body: ManualRefundRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("refund.trigger"))],
    db: Annotated[Session, Depends(get_db)],
    bill_svc: Annotated[BillService, Depends(get_bill_service)],
):
    """Force a refund on a transaction.

    Idempotent: if the underlying tx already has a refund row (any prior
    refund path — webhook, reconcile, sync-purchase failure, or a prior
    admin trigger), we return 200 with a `was_created=false` payload and
    do nothing. We still write an audit `transaction_events` row marking
    the admin attempt — ops should be able to see "Adebayo tried to
    re-trigger this on 2026-04-29 and there was already a refund."

    Non-bill transactions (e.g. wallet_funding, refund itself) reject
    with 400; refund_engine fan-out for those is owned by the relevant
    sprint (wallet refunds → S2 webhook reconciliation, not this
    endpoint).
    """
    tx = (
        db.query(Transaction)
        .filter(Transaction.reference == reference)
        .first()
    )
    if tx is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "TRANSACTION_NOT_FOUND", "message": "Transaction not found"},
        )

    # Refunds and wallet-funding don't flow through BillService refund
    # path. Be explicit; "trying to refund a refund" is operator error
    # and silent success would obscure it.
    if tx.type in (TransactionType.refund, TransactionType.wallet_funding):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "UNREFUNDABLE_TX_TYPE",
                "message": f"Cannot manually refund tx of type {tx.type.value}",
            },
        )

    # Bank transfers settle only through Anchor (settle_nip, the NIP sweep and
    # the orphan-fee sweep own every refund of the amount, the fee and the
    # stamp duty). A manual refund would stack on Anchor's own outcome: a
    # payout plus a refund, or a second refund of a failed transfer.
    if tx.type in (
        TransactionType.bank_transfer,
        TransactionType.transfer_fee,
        TransactionType.levy,
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "SETTLED_BY_ANCHOR",
                "message": (
                    "Bank transfers, their fees and stamp duty are refunded only from "
                    "Anchor's outcome. Check the NIP transfer list instead."
                ),
            },
        )

    # P2P moves money between two wallets; a manual refund would credit the
    # sender while the receiver keeps the money. The recall workflow (AML plan
    # Task 11) is the only path that can reverse one.
    if tx.type in (TransactionType.p2p_sent, TransactionType.p2p_received):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "USE_RECALL_FLOW",
                "message": (
                    "Wallet-to-wallet transfers cannot be refunded here. "
                    "Use the transfer recall process instead."
                ),
            },
        )

    # A gift card that Sogo may still deliver must not be refunded by hand:
    # the refund would stack on a later `completed` (card AND money).
    if tx.type in SOGO_TX_TYPES and tx.status in (
        TransactionStatus.pending,
        TransactionStatus.processing,
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "GIFT_CARD_IN_FLIGHT",
                "message": (
                    "This Sogo order is still in flight. Requery it first; "
                    "refund only after Sogo reports it failed."
                ),
            },
        )

    # Only a failed transaction is refunded by default. Anything else (a
    # success, or still in flight) needs the explicit override plus a real
    # reason, so a mis-click cannot pay out an order that was delivered.
    if tx.status in _REFUND_NEEDS_OVERRIDE:
        if not body.allow_non_failed:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "TRANSACTION_NOT_FAILED",
                    "message": (
                        f"This transaction is {tx.status.value}, not failed. Refund it "
                        "only if you have confirmed it was not delivered, and send "
                        "allow_non_failed with a reason of at least "
                        f"{_NON_FAILED_REASON_MIN} characters."
                    ),
                },
            )
        if len(body.reason.strip()) < _NON_FAILED_REASON_MIN:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "REASON_TOO_SHORT",
                    "message": (
                        f"Refunding a non-failed transaction needs a reason of at least "
                        f"{_NON_FAILED_REASON_MIN} characters."
                    ),
                },
            )

    # Use TransactionService.create_refund directly so we can read
    # back `was_created` — the BillService wrapper drops it. Same
    # idempotency-by-original_reference semantics as the live failure
    # path; a second admin trigger after a webhook refund is a no-op.
    # An Anchor wallet gets a ``processing`` refund + a staged Master -> user
    # book transfer here (``refund_router``); the money, the refund's success and
    # the original's walk to ``refunded`` all happen when Anchor confirms.
    status_before = tx.status.value
    credit = credit_refund_ex(
        db,
        original_tx=tx,
        amount=tx.amount,
        reason=f"admin_manual_refund: {body.reason}",
        tx_svc=bill_svc._tx,  # noqa: SLF001
        wallet_svc=bill_svc._wallet,  # noqa: SLF001
        commit=False,  # one commit below carries refund, outbox row, audit and walk
    )
    refund, was_created = credit.refund, credit.was_created

    # Audit row on the original tx — every admin action gets one, even
    # the no-op idempotent path. context records the admin actor + the
    # refund row's reference so the audit trail is self-contained.
    audit_event = TransactionEvent(
        transaction_id=tx.id,
        from_status=tx.status,
        to_status=tx.status,  # placeholder; the real transition (if any)
                              # writes its own event below via TransactionService.transition
        reason=f"admin_manual_refund_attempt: {body.reason}",
        context={
            "actor_admin_user_id": str(admin.id),
            "actor_admin_email":   admin.email,
            "refund_reference":    refund.reference,
            "refund_was_created":  was_created,
        },
    )
    db.add(audit_event)
    if (
        credit.deferred
        and was_created
        and tx.status in (TransactionStatus.success, TransactionStatus.failed)
    ):
        # Anchor wallet: the original must be ``refund_pending`` in the SAME
        # commit that stages the transfer. Otherwise a fast worker could settle
        # (and find nothing to walk) before this endpoint's transition lands.
        bill_svc._tx.transition(  # noqa: SLF001
            tx, to_status=TransactionStatus.refund_pending,
            reason=f"admin_manual_refund: {body.reason}",
            context={"actor_admin_user_id": str(admin.id)},
            commit=False,
        )
    # Audit row in the SAME commit as the refund, outbox row and event: if the
    # audit insert fails nothing above is kept.
    try:
        AdminAuditService.record(
            db,
            actor=admin,
            action="refund.trigger",
            target_type="transaction",
            target_id=tx.reference,
            before={"status": status_before},
            after={
                "refund_reference": refund.reference,
                "refund_was_created": was_created,
                "amount": tx.amount,
            },
            reason=body.reason,
            request=request,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise

    # If we just created the refund row AND the original tx isn't yet
    # in a refund-related state, walk it through success/failed →
    # refund_pending → refunded so the user-facing history reads right.
    # The state machine in TransactionService rejects illegal transitions,
    # so we gate the call site rather than try/excepting after the fact.
    if was_created and tx.status in (TransactionStatus.success, TransactionStatus.failed):
        bill_svc._tx.transition(  # noqa: SLF001
            tx, to_status=TransactionStatus.refund_pending,
            reason=f"admin_manual_refund: {body.reason}",
            context={"actor_admin_user_id": str(admin.id)},
        )
        # Anchor wallet: the money has not landed yet, so the original stays
        # ``refund_pending`` and settle walks it to ``refunded`` on COMPLETED.
        if not credit.deferred:
            bill_svc._tx.transition(  # noqa: SLF001
                tx, to_status=TransactionStatus.refunded,
                reason=f"admin_manual_refund: {body.reason}",
                context={"actor_admin_user_id": str(admin.id)},
            )

    return success(
        {
            "transaction_reference": tx.reference,
            "transaction_status":    tx.status.value,
            "refund_reference":      refund.reference,
            "refund_amount":         str(refund.amount),
            "was_created":           was_created,
        },
        request_id=getattr(request.state, "request_id", None),
    )


@router.post(
    "/users/{user_id}/resend-verification-email",
    response_model=None,
    # Same ordering rationale as admin_trigger_refund: require_admin is the
    # route-level dep (resolved before CSRF) AND a path-op param below, so an
    # unauthenticated POST hits 401 ADMIN_AUTH_REQUIRED before the 403 CSRF.
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def admin_resend_verification_email(
    user_id: str,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("users.edit"))],
    db: Annotated[Session, Depends(get_db)],
    auth_svc: Annotated[AuthService, Depends(get_auth_service)],
):
    """Re-send the email-verification OTP for a user from the admin console.

    Idempotent-friendly: an already-verified user is a 200 with
    ``sent=false, reason="already_verified"`` (not an error) so the ops UI
    can call this without first re-checking state. ``send_email_otp`` re-runs
    the same not-found / already-verified guards server-side; we map those
    raised ValueErrors back onto the identical response shapes so a race
    (user verifies between our lookup and the send) never leaks a 500.

    Not a money/transaction mutation, so no ``transaction_events`` audit row
    is written — that audit surface is tx-scoped and this touches no tx.
    """
    # Coerce the path id to a UUID with a guard so a malformed id maps to a
    # clean 404 rather than a 500 (same convention as
    # AdminService.get_user_detail).
    try:
        uid = uuid.UUID(user_id)
    except (TypeError, ValueError):
        uid = None
    user = (
        db.query(User).filter(User.id == uid).first()
        if uid is not None
        else None
    )
    if user is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "USER_NOT_FOUND", "message": "User not found"},
        )

    # Audit first and commit: sending an email cannot be rolled back, so the
    # record must exist before the side effect happens.
    try:
        AdminAuditService.record(
            db,
            actor=admin,
            action="user.resend_verification",
            target_type="user",
            target_id=str(user.id),
            after={"already_verified": bool(user.email_verified)},
            request=request,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise

    if user.email_verified:
        return success(
            {"sent": False, "reason": "already_verified", "email": user.email},
            request_id=getattr(request.state, "request_id", None),
        )

    try:
        await auth_svc.send_email_otp(user.email)
    except ValueError as exc:
        # Defensive re-mapping of send_email_otp's own guards onto the same
        # shapes as above — the state could have changed under us.
        code = str(exc)
        if code == "EMAIL_ALREADY_VERIFIED":
            return success(
                {"sent": False, "reason": "already_verified", "email": user.email},
                request_id=getattr(request.state, "request_id", None),
            )
        if code == "USER_NOT_FOUND":
            raise HTTPException(
                status_code=404,
                detail={"code": "USER_NOT_FOUND", "message": "User not found"},
            ) from exc
        raise

    return success(
        {"sent": True, "email": user.email},
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/refunds", response_model=None)
async def admin_list_refunds(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("tx.view"))],
    db: Annotated[Session, Depends(get_db)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status: str | None = Query(default=None),
):
    """Filterable, paginated refund list for the platform-admin refunds page.

    ``status`` takes the UI vocabulary (``pending``/``processed``/``failed``) —
    a DERIVED status the service maps from the refund row's raw DB enum. A bad
    value is a 400 ``INVALID_FILTER`` (parsed here, like Tasks 9/10), never a
    500. ``limit`` is bounded 1..100 (422 on violation).
    """
    status_filter = parse_enum_or_400(RefundStatusFilter, status, field="status")
    data = AdminService(db=db).list_refunds(
        limit=limit, offset=offset,
        status=status_filter.value if status_filter else None,
    )
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.get("/overview", response_model=None)
async def admin_overview(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("tx.view"))],
    db: Annotated[Session, Depends(get_db)],
    days: int = 7,
):
    days = max(1, min(days, 90))
    data = AdminService(db=db).overview(days=days)
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.get("/transactions", response_model=None)
async def admin_list_transactions(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("tx.view"))],
    db: Annotated[Session, Depends(get_db)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    type: str | None = Query(default=None),
    exclude_type: str | None = Query(default=None),
    status: str | None = Query(default=None),
    date_from: datetime | None = Query(
        default=None, description="Inclusive lower bound (ISO 8601)"
    ),
    date_to: datetime | None = Query(
        default=None, description="Exclusive upper bound (ISO 8601)"
    ),
    user_id: str | None = Query(default=None),
    q: str | None = Query(default=None),
):
    """Filterable, paginated transaction list for the ops dashboard.

    ``limit`` is bounded 1..100 (422 on violation) so a runaway client
    can't pull the whole table in one page. ``date_from`` is inclusive,
    ``date_to`` exclusive. Bad ``type``/``status`` values are a 400
    ``INVALID_FILTER`` (client error), never a 500.
    """
    type_enum = parse_enum_or_400(TransactionType, type, field="type")
    exclude_type_enum = parse_enum_or_400(TransactionType, exclude_type, field="exclude_type")
    status_enum = parse_enum_or_400(TransactionStatus, status, field="status")
    data = AdminService(db=db).list_transactions(
        limit=limit, offset=offset, type_=type_enum, exclude_type=exclude_type_enum,
        status=status_enum, date_from=date_from, date_to=date_to, user_id=user_id, q=q,
    )
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.get("/transactions/{reference}", response_model=None)
async def admin_transaction_detail(
    reference: str,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("tx.view"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Full investigation payload for one transaction — tx + user summary
    + linked payment + ordered event timeline. 404 on unknown reference."""
    data = AdminService(db=db).get_transaction_detail(reference=reference)
    if data is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "TRANSACTION_NOT_FOUND", "message": "Transaction not found"},
        )
    return success(
        _hide_contact_details(admin, data), request_id=getattr(request.state, "request_id", None)
    )


@router.post(
    "/transactions/{reference}/requery",
    response_model=None,
    # require_admin first so an unauthenticated POST resolves to 401
    # ADMIN_AUTH_REQUIRED before the CSRF 403 — same ordering rationale as
    # admin_trigger_refund (Task 6). POST won't shadow the GET detail route.
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def admin_requery_transaction(
    reference: str,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("tx.requery"))],
    db: Annotated[Session, Depends(get_db)],
    vtpass: Annotated[BillProvider, Depends(get_vtpass_provider)],
    paystack: Annotated[PaymentProvider, Depends(get_paystack_provider)],
):
    """Re-poll the provider for a STUCK transaction and apply the outcome.

    The on-demand twin of the periodic reconcile sweep — backs the
    dashboard "Needs attention → Requery" action. Reuses the EXACT
    reconcile transitions:

      * bill tx → ``BillProvider.requery`` + ``BillService.apply_provider_result``
        (mirrors ``_reconcile_bills``);
      * wallet_funding tx → Paystack ``verify`` on the linked Payment +
        wallet credit / transition (mirrors ``_reconcile``).

    Terminal txs (success/failed/refund_*) are a no-op — the provider is
    NOT called and the response carries ``requeried=false``. Unknown
    reference → 404 ``TRANSACTION_NOT_FOUND``.
    """
    result = await AdminService(db=db).requery_transaction(
        reference=reference,
        actor_admin_id=admin.id,
        bill_provider=vtpass,
        payment_provider=paystack,
        actor=admin,
        request=request,
    )
    if result is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "TRANSACTION_NOT_FOUND", "message": "Transaction not found"},
        )
    return success(result, request_id=getattr(request.state, "request_id", None))


@router.get("/users", response_model=None)
async def admin_list_users(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("users.view"))],
    db: Annotated[Session, Depends(get_db)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    q: str | None = Query(default=None),
    tier: str | None = Query(default=None),
    status: str | None = Query(default=None),
):
    """Filterable, paginated user list for the admin dashboard.

    ``q`` matches name/email/phone. ``tier`` is a KYC-level enum filter
    (bad value → 400 ``INVALID_FILTER``). ``status`` is a free-text
    active/deleted filter handled in the service. Full PII returned —
    trusted surface.
    """
    raw_tier = f"tier_{tier}" if tier and tier.isdigit() else tier
    tier_enum = parse_enum_or_400(KycLevel, raw_tier, field="tier")
    data = AdminService(db=db).list_users(
        limit=limit, offset=offset, q=q, tier=tier_enum, status=status
    )
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.get("/notifications", response_model=None)
async def admin_list_notifications(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("users.view"))],
    db: Annotated[Session, Depends(get_db)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    channel: str | None = Query(default=None),
    status: str | None = Query(default=None),
    event: str | None = Query(default=None),
    user_id: str | None = Query(default=None),
):
    """Filterable, paginated notification-log read for the admin dashboard.

    Read-only view over the delivery audit trail. ``limit`` is bounded 1..100
    (422 on violation). Bad ``channel``/``status`` values are a 400
    ``INVALID_FILTER`` (client error), never a 500; ``event``/``user_id`` are
    exact-match free-text filters.
    """
    channel_enum = parse_enum_or_400(NotificationChannel, channel, field="channel")
    status_enum = parse_enum_or_400(NotificationLogStatus, status, field="status")
    data = AdminService(db=db).list_notifications(
        limit=limit, offset=offset, channel=channel_enum,
        status=status_enum, event=event, user_id=user_id,
    )
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.get("/anchor/accounts", response_model=None)
async def admin_anchor_review_list(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("anchor.view"))],
    db: Annotated[Session, Depends(get_db)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status: str | None = Query(default=None),
):
    """Anchor accounts needing review. ``status`` is one of kyc_rejected,
    kyc_error, phone_reverify (default: all three); other values are 400."""
    status_enum = parse_enum_or_400(AnchorAccountStatus, status, field="status")
    if status_enum not in (
        None,
        AnchorAccountStatus.kyc_rejected,
        AnchorAccountStatus.kyc_error,
        AnchorAccountStatus.phone_reverify,
    ):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_FILTER",
                "message": f"Invalid value for status: {status!r}",
            },
        )
    data = AdminService(db=db).list_anchor_review(
        limit=limit, offset=offset, status=status_enum
    )
    return success(data, request_id=getattr(request.state, "request_id", None))


class DriftAcknowledgeRequest(BaseModel):
    note: str = Field(min_length=3, max_length=500)


@router.get("/anchor/drifts", response_model=None)
async def admin_anchor_drift_list(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("anchor.view"))],
    db: Annotated[Session, Depends(get_db)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status: str | None = Query(default=None),
):
    """Anchor balance drifts. ``status`` is suspect, open, acknowledged or
    cleared (default open); other values are 400 ``INVALID_FILTER``."""
    status_enum = parse_enum_or_400(DriftStatus, status, field="status") or DriftStatus.open
    data = AdminService(db=db).list_anchor_drifts(
        limit=limit, offset=offset, status=status_enum
    )
    return success(
        _hide_contact_details(admin, data), request_id=getattr(request.state, "request_id", None)
    )


@router.get("/anchor/book-transfers", response_model=None)
async def admin_anchor_book_transfer_list(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("anchor.view"))],
    db: Annotated[Session, Depends(get_db)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status: str | None = Query(default=None),
    min_attempts: int = Query(default=0, ge=0),
):
    """Anchor book transfer outbox. ``status`` is queued, sending, completed,
    failed or late_completed (default all); other values are 400
    ``INVALID_FILTER``. ``min_attempts`` keeps rows tried at least that often."""
    status_enum = parse_enum_or_400(BookStatus, status, field="status")
    data = AdminService(db=db).list_anchor_book_transfers(
        limit=limit, offset=offset, status=status_enum, min_attempts=min_attempts
    )
    return success(
        _hide_contact_details(admin, data), request_id=getattr(request.state, "request_id", None)
    )


@router.get("/anchor/nip-transfers", response_model=None)
async def admin_anchor_nip_transfer_list(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("anchor.view"))],
    db: Annotated[Session, Depends(get_db)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status: str | None = Query(default=None),
):
    """Bank transfer (NIP) outbox. ``status`` is sending, pending, successful,
    failed or reversed (default all); other values are 400 ``INVALID_FILTER``.
    Ids, kobo amounts, age and outcome code only."""
    status_enum = parse_enum_or_400(NipStatus, status, field="status")
    data = AdminService(db=db).list_anchor_nip_transfers(
        limit=limit, offset=offset, status=status_enum
    )
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.get("/anchor/migrations", response_model=None)
async def admin_anchor_migration_list(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("anchor.view"))],
    db: Annotated[Session, Depends(get_db)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status: str | None = Query(default=None),
):
    """Wallet migrations to Anchor. ``status`` is staged, retrying, needs_ops or
    completed (default all); other values are 400 ``INVALID_FILTER``. Ids, kobo
    amounts, attempts and age only: no names or contact details."""
    status_enum = parse_enum_or_400(MigrationStatus, status, field="status")
    data = AdminService(db=db).list_anchor_migrations(
        limit=limit, offset=offset, status=status_enum
    )
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.post(
    "/anchor/book-transfers/{transfer_id}/retry",
    response_model=None,
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def admin_anchor_book_transfer_retry(
    transfer_id: str,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("anchor.retry"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Make a queued or sending credit row due now. Moves no money itself; the
    outbox sweep sends it on its next tick."""
    try:
        data = AdminService(db=db).retry_anchor_book_transfer(
            transfer_id=transfer_id, admin=admin, request=request
        )
    except ValueError as exc:
        code = str(exc)
        if code == "BOOK_TRANSFER_NOT_FOUND":
            raise HTTPException(
                status_code=404,
                detail={"code": code, "message": "Book transfer not found"},
            ) from exc
        if code == "BOOK_TRANSFER_NOT_RETRYABLE":
            raise HTTPException(
                status_code=409,
                detail={
                    "code": code,
                    "message": "Only a queued or sending credit transfer can be retried.",
                },
            ) from exc
        raise
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.post(
    "/anchor/drifts/{drift_id}/acknowledge",
    response_model=None,
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def admin_anchor_drift_acknowledge(
    drift_id: str,
    body: DriftAcknowledgeRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("anchor.retry"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Acknowledge an open drift with a note. Moves no money; a later pass
    that still mismatches opens a fresh suspect row."""
    try:
        data = AdminService(db=db).acknowledge_anchor_drift(
            drift_id=drift_id, note=body.note.strip(), admin=admin, request=request
        )
    except ValueError as exc:
        code = str(exc)
        if code == "DRIFT_NOT_FOUND":
            raise HTTPException(
                status_code=404,
                detail={"code": code, "message": "Drift not found"},
            ) from exc
        if code == "DRIFT_NOT_OPEN":
            raise HTTPException(
                status_code=409,
                detail={"code": code, "message": "Only an open drift can be acknowledged."},
            ) from exc
        raise
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.get("/transfer-reports", response_model=None)
async def admin_transfer_report_list(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("reports.view"))],
    db: Annotated[Session, Depends(get_db)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status: str | None = Query(default=None),
):
    """Transfer reports. ``status`` is open or resolved (default all); other
    values are 400 ``INVALID_FILTER``."""
    status_enum = parse_enum_or_400(TransferReportStatus, status, field="status")
    data = AdminService(db=db).list_transfer_reports(
        limit=limit, offset=offset, status=status_enum
    )
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.post(
    "/transfer-reports/{report_id}/resolve",
    response_model=None,
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def admin_transfer_report_resolve(
    report_id: str,
    body: ResolveReportRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("reports.resolve"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Resolve an open report with a note. Moves no money."""
    try:
        data = AdminService(db=db).resolve_transfer_report(
            report_id=report_id,
            resolution_note=body.resolution_note.strip(),
            admin=admin,
            request=request,
        )
    except ValueError as exc:
        code = str(exc)
        if code == "REPORT_NOT_FOUND":
            raise HTTPException(
                status_code=404,
                detail={"code": code, "message": "Report not found"},
            ) from exc
        if code == "REPORT_NOT_OPEN":
            raise HTTPException(
                status_code=409,
                detail={"code": code, "message": "Only an open report can be resolved."},
            ) from exc
        raise
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.get("/users/{user_id}", response_model=None)
async def admin_user_detail(
    user_id: str,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("users.view"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Full profile payload for one user — profile + wallet + referral +
    recent transactions. 404 ``USER_NOT_FOUND`` on unknown or non-UUID id."""
    data = AdminService(db=db).get_user_detail(user_id=user_id)
    if data is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "USER_NOT_FOUND", "message": "User not found"},
        )
    # Reading a profile exposes PII, so the view itself is an audited event
    # (list pages are not). The audit write is a commit of its own.
    try:
        AdminAuditService.record(
            db,
            actor=admin,
            action="user.view",
            target_type="user",
            target_id=data["id"] if isinstance(data, dict) and "id" in data else user_id,
            request=request,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return success(data, request_id=getattr(request.state, "request_id", None))


@router.patch(
    "/users/{user_id}",
    response_model=None,
    # Same ordering rationale as admin_trigger_refund (Task 6): require_admin
    # is the route-level dep (resolved before CSRF) AND a path-op param below,
    # so an unauthenticated PATCH hits 401 ADMIN_AUTH_REQUIRED before the 403
    # CSRF check. PATCH won't shadow the GET detail route on the same path.
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def admin_update_user(
    user_id: str,
    body: AdminUserUpdateRequest,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("users.edit"))],
    db: Annotated[Session, Depends(get_db)],
    token_store: Annotated[TokenStore, Depends(get_token_store)],
):
    """Edit a user's basic identity fields (name / email / phone).

    True PATCH: only the supplied fields change (``exclude_unset``), an empty
    body is a 400 ``NO_FIELDS``. Email/phone changes apply without an OTP (the
    admin is trusted) but carry the same re-verification side effects as the
    user's own flows: an email change clears ``email_verified``; a phone change
    clears ``phone_verified`` AND signs the user out (all tokens revoked).

    Returns the SAME payload shape as ``GET /admin/users/{id}`` so the console
    can swap its user-detail state directly.
    """
    try:
        data = await AdminService(db=db).update_user(
            user_id=user_id,
            patch=body.model_dump(exclude_unset=True),
            actor=admin,
            token_store=token_store,
            request=request,
        )
    except ValueError as exc:
        code = str(exc)
        status = _UPDATE_USER_ERROR_STATUS.get(code)
        if status is None:
            raise
        raise HTTPException(
            status_code=status,
            detail={"code": code, "message": _UPDATE_USER_ERROR_MESSAGE[code]},
        ) from exc
    return success(data, request_id=getattr(request.state, "request_id", None))
