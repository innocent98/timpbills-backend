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
import ipaddress
import uuid
from dataclasses import fields
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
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
    require_step_up,
)
from app.db.models._enums import (
    BookStatus,
    MigrationStatus,
    NipStatus,
    TransactionStatus,
    TransactionType,
    TransferReportStatus,
    UserAccessState,
)
from app.db.models.admin_user import AdminUser
from app.db.models.anchor_account import AnchorAccountStatus
from app.db.models.anchor_balance_drift import DriftStatus
from app.db.models.notification_log import (
    NotificationChannel,
    NotificationLogStatus,
)
from app.db.models.user import KycLevel, User
from app.integrations.paystack.base import PaymentProvider
from app.integrations.vtpass.base import BillProvider
from app.middleware.admin_contact_mask import STATE_SELF_MASKED_KEY
from app.schemas.admin_user_update import AdminUserUpdateRequest
from app.schemas.transfer_reports import ResolveReportRequest
from app.services import transaction_facts_service as tx_facts
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_manual_refund_service import (
    check_refundable,
    execute_manual_refund,
    refund_threshold,
)
from app.services.admin_permissions import has_permission
from app.services.admin_service import AdminService, TxSearch
from app.services.auth_service import AuthService
from app.services.bill_service import BillService
from app.services.token_store import TokenStore
from app.utils.responses import success

# AML Task 6a: transaction search and export bounds.
EXPORT_MAX_ROWS = 10_000
_MAX_REFERENCES = 50
_AMOUNT_FILTER_MAX = Decimal("1000000000000")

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


# Customer emails and phones are masked centrally for roles without
# users.view: see app/middleware/admin_contact_mask.py.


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
    response: Response,
    admin: Annotated[AdminUser, Depends(require_permission("refund.trigger"))],
    _step_up: Annotated[AdminUser, Depends(require_step_up())],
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
    tx = check_refundable(
        db, reference=reference, reason=body.reason, allow_non_failed=body.allow_non_failed
    )
    # An already-refunded transaction is an idempotent no-op whatever its amount, so
    # it never opens a second approval.
    if tx.amount > refund_threshold(db) and tx.status is not TransactionStatus.refunded:
        # Above the threshold a second person decides (N8). The request freezes the
        # reference, reason and override; the guards run again when it is approved.
        if not has_permission(admin.role, "refund.large.request"):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "ADMIN_FORBIDDEN",
                    "message": "Your role does not allow this action",
                    "details": {"permission": "refund.large.request"},
                },
            )
        try:
            approval = AdminApprovalService.request(
                db, actor=admin, action_type="refund.large",
                payload={
                    "reference": tx.reference,
                    "reason": body.reason,
                    "allow_non_failed": body.allow_non_failed,
                    "amount": str(tx.amount),
                },
                reason=body.reason, request=request,
            )
        except AdminApprovalError as exc:
            raise HTTPException(
                status_code=exc.status, detail={"code": exc.code, "message": exc.message}
            ) from exc
        response.status_code = 202
        return success(
            {"approval_required": True, "approval": AdminApprovalService.serialize(db, approval)},
            request_id=getattr(request.state, "request_id", None),
        )
    data = execute_manual_refund(
        db, admin=admin, tx=tx, reason=body.reason, request=request, bill_svc=bill_svc
    )
    return success(data, request_id=getattr(request.state, "request_id", None))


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


@router.delete(
    "/users/{user_id}/business-name",
    response_model=None,
    dependencies=[Depends(require_admin), Depends(require_admin_csrf)],
)
async def admin_clear_business_name(
    user_id: str,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("users.edit"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Scan to pay: clear a user's business QR name (impersonation, abuse).
    Their business code stops working at once (epoch bump). Writes the chained
    admin audit row and a ``qr_business_name_events`` row in one commit."""
    from app.services.scan_to_pay_service import ScanToPayService  # noqa: PLC0415

    try:
        uid = uuid.UUID(user_id)
    except (TypeError, ValueError):
        uid = None
    user = db.query(User).filter(User.id == uid).first() if uid is not None else None
    if user is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "USER_NOT_FOUND", "message": "User not found"},
        )
    try:
        old = ScanToPayService(db, None).admin_clear_business_name(user.id, admin.id)
        if old is not None:
            AdminAuditService.record(
                db,
                actor=admin,
                action="user.business_name_clear",
                target_type="user",
                target_id=str(user.id),
                before={"business_name": old},
                after={"business_name": None},
                request=request,
            )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return success(
        {"cleared": old is not None, "business_name": None},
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


def _amount_or_400(raw: str | None, *, field: str) -> Decimal | None:
    if raw is None or raw.strip() == "":
        return None
    try:
        value = Decimal(raw.strip())
    except InvalidOperation:
        value = None
    if (
        value is None
        or not value.is_finite()
        or value < 0
        or value > _AMOUNT_FILTER_MAX
        or value.as_tuple().exponent < -2  # naira has kobo, nothing finer
    ):
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_FILTER", "message": f"Invalid value for {field}"},
        )
    return value


def _invalid_filter(field: str) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={"code": "INVALID_FILTER", "message": f"Invalid value for {field}"},
    )


def tx_search_params(
    type: str | None = Query(default=None),
    exclude_type: str | None = Query(default=None),
    status: str | None = Query(default=None),
    date_from: datetime | None = Query(
        default=None, description="Inclusive lower bound (ISO 8601)"
    ),
    date_to: datetime | None = Query(default=None, description="Exclusive upper bound (ISO 8601)"),
    user_id: str | None = Query(default=None),
    q: str | None = Query(default=None),
    amount_min: str | None = Query(default=None, description="Naira, inclusive"),
    amount_max: str | None = Query(default=None, description="Naira, inclusive"),
    direction: str | None = Query(default=None, description="in, out or internal"),
    counterparty: str | None = Query(
        default=None,
        description="A user id, an account number, or a counterparty_key from a detail",
    ),
    device_id: str | None = Query(default=None),
    ip: str | None = Query(default=None),
    references: str | None = Query(default=None, description="Comma separated, at most 50"),
    flagged: bool | None = Query(default=None, description="Has an active admin flag"),
) -> TxSearch:
    """Every transaction filter, validated once for the list and the export.
    A bad value is a 400 ``INVALID_FILTER`` (client error), never a 500."""
    if direction is not None and direction not in tx_facts.DIRECTIONS:
        raise _invalid_filter("direction")
    counterparty_key = None
    if counterparty is not None and counterparty.strip():
        counterparty_key = tx_facts.counterparty_query_key(counterparty)
        if counterparty_key is None:
            raise _invalid_filter("counterparty")
    ip_address = None
    if ip is not None and ip.strip():
        try:
            ip_address = str(ipaddress.ip_address(ip.strip()))
        except ValueError:
            raise _invalid_filter("ip") from None
    refs: tuple[str, ...] = ()
    if references:
        refs = tuple(dict.fromkeys(r.strip() for r in references.split(",") if r.strip()))
        if len(refs) > _MAX_REFERENCES or any(len(r) > 64 for r in refs):
            raise _invalid_filter("references")
    return TxSearch(
        type_=parse_enum_or_400(TransactionType, type, field="type"),
        exclude_type=parse_enum_or_400(TransactionType, exclude_type, field="exclude_type"),
        status=parse_enum_or_400(TransactionStatus, status, field="status"),
        date_from=date_from,
        date_to=date_to,
        user_id=user_id,
        q=q,
        amount_min=_amount_or_400(amount_min, field="amount_min"),
        amount_max=_amount_or_400(amount_max, field="amount_max"),
        direction=direction,
        counterparty_key=counterparty_key,
        device_id=(device_id or "").strip()[:64] or None,
        ip_address=ip_address,
        references=refs,
        flagged=flagged,
    )


@router.get("/transactions", response_model=None)
async def admin_list_transactions(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("tx.view"))],
    db: Annotated[Session, Depends(get_db)],
    search: Annotated[TxSearch, Depends(tx_search_params)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    """Filterable, paginated transaction list for the ops dashboard.

    ``limit`` is bounded 1..100 (422 on violation) so a runaway client
    can't pull the whole table in one page. ``date_from`` is inclusive,
    ``date_to`` exclusive. Bad filter values are a 400 ``INVALID_FILTER``
    (client error), never a 500. AML Task 6a adds the facts filters
    (direction, counterparty, device, ip), amount range and a reference list.
    """
    _refuse_device_filters(admin, search)
    data = AdminService(db=db).list_transactions(limit=limit, offset=offset, search=search)
    return success(data, request_id=getattr(request.state, "request_id", None))


def _sees_device(admin: AdminUser) -> bool:
    """Device id and ip are personal data: only roles that may see a customer's
    details (``users.view``) get them, like contacts."""
    return has_permission(admin.role, "users.view")


def _refuse_device_filters(admin: AdminUser, search: TxSearch) -> None:
    if (search.device_id or search.ip_address) and not _sees_device(admin):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "FILTER_NOT_ALLOWED",
                "message": "Your role cannot search by device or ip address.",
            },
        )


def _search_for_audit(search: TxSearch) -> dict:
    """The filters as stored in the audit row (the counterparty as its key,
    never as typed, so a typed account number is not kept)."""
    out: dict = {}
    for f in fields(search):
        value = getattr(search, f.name)
        if value in (None, ()):
            continue
        if isinstance(value, enum.Enum):
            value = value.value
        elif isinstance(value, (Decimal, datetime)):
            value = value.isoformat() if isinstance(value, datetime) else str(value)
        elif isinstance(value, tuple):
            value = list(value)
        out[f.name] = value
    return out


@router.get("/transactions/export", response_model=None)
async def admin_export_transactions(
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("tx.export"))],
    db: Annotated[Session, Depends(get_db)],
    search: Annotated[TxSearch, Depends(tx_search_params)],
):
    """CSV of every transaction matching the list filters (AML Task 6a).

    Audited (``tx.export``). Refused with 422 ``EXPORT_TOO_LARGE`` above
    ``EXPORT_MAX_ROWS`` rows: narrow the filters. The file has no contact
    columns, no device or ip and no full account numbers, so it is marked
    self-masked for the contact-mask middleware (finance may download it).
    """
    _refuse_device_filters(admin, search)
    total, body = AdminService(db=db).export_transactions(search, max_rows=EXPORT_MAX_ROWS)
    if body is None:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "EXPORT_TOO_LARGE",
                "message": f"{total} transactions match. Narrow the filters to "
                f"{EXPORT_MAX_ROWS} or fewer.",
                "details": {"total": total, "max_rows": EXPORT_MAX_ROWS},
            },
        )
    AdminAuditService.record(
        db,
        actor=admin,
        action="tx.export",
        target_type="transactions",
        target_id=None,
        after={"filters": _search_for_audit(search), "row_count": total},
        request=request,
    )
    db.commit()
    setattr(request.state, STATE_SELF_MASKED_KEY, True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="transactions-{stamp}.csv"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/transactions/{reference}", response_model=None)
async def admin_transaction_detail(
    reference: str,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("tx.view"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Full investigation payload for one transaction — tx + user summary
    + linked payment + ordered event timeline. 404 on unknown reference."""
    data = AdminService(db=db).get_transaction_detail(
        reference=reference, show_device=_sees_device(admin)
    )
    if data is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "TRANSACTION_NOT_FOUND", "message": "Transaction not found"},
        )
    return success(
        data, request_id=getattr(request.state, "request_id", None)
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
    access_state: str | None = Query(default=None),
):
    """Filterable, paginated user list for the admin dashboard.

    ``q`` matches name/email/phone. ``tier`` is a KYC-level enum filter
    (bad value → 400 ``INVALID_FILTER``). ``status`` is a free-text
    active/deleted filter handled in the service. Full PII returned —
    trusted surface.
    """
    raw_tier = f"tier_{tier}" if tier and tier.isdigit() else tier
    tier_enum = parse_enum_or_400(KycLevel, raw_tier, field="tier")
    state_enum = parse_enum_or_400(UserAccessState, access_state, field="access_state")
    data = AdminService(db=db).list_users(
        limit=limit, offset=offset, q=q, tier=tier_enum, status=status, access_state=state_enum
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
        data, request_id=getattr(request.state, "request_id", None)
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
        data, request_id=getattr(request.state, "request_id", None)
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
    overdue: bool = Query(default=False),
):
    """Transfer reports. ``status`` is one of the report statuses (default all);
    other values are 400 ``INVALID_FILTER``. ``overdue`` keeps only reports past
    their response time."""
    status_enum = parse_enum_or_400(TransferReportStatus, status, field="status")
    data = AdminService(db=db).list_transfer_reports(
        limit=limit,
        offset=offset,
        status=status_enum,
        overdue=overdue,
        show_recall=has_permission(admin.role, "recall.decide"),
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
    """Resolve an open report with a note. Moves no money. A report with a
    hold, a waiting reversal or a reversal behind it takes a recall decision."""
    try:
        data = AdminService(db=db).resolve_transfer_report(
            report_id=report_id,
            resolution_note=body.resolution_note.strip(),
            admin=admin,
            request=request,
        )
    except AdminApprovalError as exc:
        db.rollback()
        raise HTTPException(
            status_code=exc.status, detail={"code": exc.code, "message": exc.message}
        ) from exc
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
