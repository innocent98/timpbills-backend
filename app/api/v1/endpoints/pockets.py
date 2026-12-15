"""Savings pockets (plan 4.4, Task P3).

Money in a pocket stays in the user's account: ``GET /wallet`` ``balance`` is
the whole account, ``available_balance`` what they can spend, ``pockets_total``
what is set aside. Every ``available_balance`` here is the figure the customer
is shown (``WalletService.available_balance(shown=True)``), and a deposit is capped
by that same figure, so a silent compliance hold cannot be inferred from these
screens or measured by moving money in (``PocketService.deposit``).

While ``POCKETS_ENABLED`` is off, creating, editing and adding money answer 403
``FEATURE_DISABLED``; the list, the detail, moving money back and deleting keep
working so switching the flag off never strands anyone's money (plan 9). The
list says which through ``enabled``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import ROUND_FLOOR, Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from redis.asyncio import Redis
from sqlalchemy.orm import Session

from app.api.deps import (
    get_db,
    get_idempotency_service,
    get_redis,
    require_full_auth_gates,
    require_idempotency_key,
    require_pin_token,
    require_supported_app,
)
from app.core.config import settings
from app.core.limiter import limiter, per_user_or_ip
from app.db.models._enums import POCKET_COLOUR_HEX, PocketColour, WalletProvider
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.schemas.pockets import (
    PocketCreateRequest,
    PocketDepositRequest,
    PocketLockRequest,
    PocketUpdateRequest,
    PocketWithdrawRequest,
)
from app.services import pocket_lock
from app.services.idempotency_service import IdempotencyConflict, IdempotencyService
from app.services.pocket_service import MoveResult, PocketError, PocketService, lock_state_of
from app.services.wallet_service import WalletService
from app.utils.responses import success

router = APIRouter(prefix="/pockets", tags=["pockets"])

_HUNDRED = Decimal("100")
_ZERO = Decimal("0.00")


def get_pocket_service(
    db: Session = Depends(get_db), redis: Redis = Depends(get_redis)
) -> PocketService:
    return PocketService(db, redis)


def _http(exc: PocketError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail={"code": exc.code, "message": exc.message})


def _money(value) -> str:
    return format(Decimal(value or 0).quantize(Decimal("0.01")), "f")


def _lock_body(p: SavingsPocket, now: datetime) -> dict:
    """Always present, so the app never tests for a missing key. ``until``,
    ``break_ready_at`` and ``break_available_at`` are ``null`` unless the lock is
    in force (and, for the last, a cancelled break is holding the next one back)."""
    state = lock_state_of(p, now)
    in_force = state is not pocket_lock.LockState.none
    breaking = state is pocket_lock.LockState.breaking
    # After a cancelled break, the first moment a new one may be asked; ``null``
    # when a break can be asked now (or there is no lock in force).
    hold = p.lock_break_next_at
    held = (
        in_force
        and not breaking
        and hold is not None
        and pocket_lock.aware(now) < pocket_lock.aware(hold)
    )
    return {
        "state": state.value,
        "until": p.lock_until.isoformat() if in_force else None,
        "break_requested_at": p.lock_break_requested_at.isoformat() if breaking else None,
        "break_ready_at": p.lock_break_effective_at.isoformat() if breaking else None,
        "break_available_at": pocket_lock.aware(hold).isoformat() if held else None,
    }


def pocket_body(p: SavingsPocket, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    balance = Decimal(p.balance)
    target = Decimal(p.target_amount)
    percent = min((balance * _HUNDRED / target).to_integral_value(ROUND_FLOOR), _HUNDRED)
    return {
        "id": str(p.id),
        "name": p.name,
        "colour": p.colour,
        "colour_hex": POCKET_COLOUR_HEX[PocketColour(p.colour)],
        "balance": _money(balance),
        "target_amount": _money(target),
        "progress_percent": int(percent),
        "left_to_save": _money(max(target - balance, _ZERO)),
        "goal_reached": p.goal_reached_at is not None,
        "goal_reached_at": p.goal_reached_at.isoformat() if p.goal_reached_at else None,
        "status": p.status,
        "target_date": p.target_date.isoformat() if p.target_date else None,
        "lock": _lock_body(p, now),
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


def _tx_body(tx: Transaction | None) -> dict | None:
    if tx is None:
        return None
    return {
        "reference": tx.reference,
        "type": tx.type.value,
        "status": tx.status.value,
        "amount": _money(tx.amount),
        "created_at": tx.created_at.isoformat() if tx.created_at else None,
    }


def _shown_available(db: Session, user_id: UUID) -> str:
    return _money(WalletService(db=db).available_balance(user_id=user_id, shown=True))


def _move_body(db: Session, user_id: UUID, res: MoveResult) -> dict:
    return {
        "pocket": pocket_body(res.pocket),
        "moved": _money(res.moved),
        "available_balance": _shown_available(db, user_id),
        "transaction": _tx_body(res.transaction),
    }


def _rid(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


# ── reads ────────────────────────────────────────────────────────────────────


@router.get("", response_model=None)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def list_pockets(
    request: Request,
    user: User = Depends(require_full_auth_gates),
    svc: PocketService = Depends(get_pocket_service),
    db: Session = Depends(get_db),
):
    """One call feeds the Pockets list, the colour split bar and Home's
    "Saved" figure."""
    pockets = svc.list_open(user.id)
    limits = svc.limits()
    provider = db.query(Wallet.provider).filter(Wallet.user_id == user.id).scalar()
    enabled = bool(settings.POCKETS_ENABLED and provider is WalletProvider.anchor)
    total = sum((Decimal(p.balance) for p in pockets), _ZERO)
    return success(
        {
            "enabled": enabled,
            "total_saved": _money(total),
            "available_balance": _shown_available(db, user.id),
            "pocket_count": len(pockets),
            "max_pockets": limits.max_open,
            "can_create": enabled and len(pockets) < limits.max_open,
            "min_deposit": _money(limits.min_deposit),
            "min_target": _money(limits.min_target),
            "lock_rules": {
                "min_days": pocket_lock.LOCK_MIN_DAYS,
                "max_months": pocket_lock.LOCK_MAX_MONTHS,
                "cooling_hours": int(pocket_lock.LOCK_COOLING.total_seconds() // 3600),
                "break_cooldown_hours": int(pocket_lock.BREAK_COOLDOWN.total_seconds() // 3600),
            },
            # The display only target date: tomorrow at the earliest, 10 years at the latest.
            "target_date_rules": {
                "min_days": 1,
                "max_years": pocket_lock.TARGET_DATE_MAX_YEARS,
            },
            "pockets": [pocket_body(p) for p in pockets],
        },
        request_id=_rid(request),
    )


@router.get("/{pocket_id}", response_model=None)
@limiter.limit("60/minute", key_func=per_user_or_ip)
async def get_pocket(
    request: Request,
    pocket_id: UUID,
    user: User = Depends(require_full_auth_gates),
    svc: PocketService = Depends(get_pocket_service),
    db: Session = Depends(get_db),
):
    try:
        pocket = svc.get_open(user.id, pocket_id)
    except PocketError as exc:
        raise _http(exc) from None
    entries = svc.recent_entries(pocket.id)
    refs = {
        t.id: t.reference
        for t in db.query(Transaction.id, Transaction.reference).filter(
            Transaction.id.in_([e.transaction_id for e in entries if e.transaction_id])
        )
    }
    return success(
        {
            "pocket": pocket_body(pocket),
            "available_balance": _shown_available(db, user.id),
            "entries": [
                {
                    "id": str(e.id),
                    "kind": e.kind,
                    "amount": _money(e.amount),
                    "pocket_balance_after": _money(e.pocket_balance_after),
                    "reference": refs.get(e.transaction_id),
                    "created_at": e.created_at.isoformat() if e.created_at else None,
                }
                for e in entries
            ],
        },
        request_id=_rid(request),
    )


# ── create and edit ──────────────────────────────────────────────────────────


@router.post(
    "", response_model=None, status_code=201, dependencies=[Depends(require_supported_app)]
)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def create_pocket(
    request: Request,
    body: PocketCreateRequest,
    idem_key: str = Depends(require_idempotency_key),
    user: User = Depends(require_full_auth_gates),
    svc: PocketService = Depends(get_pocket_service),
    idem: IdempotencyService = Depends(get_idempotency_service),
):
    req_hash = idem.hash_body(
        user_id=str(user.id),
        endpoint="/pockets",
        body={
            "name": body.name,
            "target_amount": str(body.target_amount),
            "colour": body.colour,
            "target_date": body.target_date,
            "lock_until": body.lock_until,
        },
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
        ) from None
    if state == "hit":
        return cached[1]
    if state == "in_flight":
        raise _http(PocketError("TX_IN_FLIGHT", 409, "Your pocket is still being created."))
    try:
        pocket = svc.create(
            user.id,
            name=body.name,
            target_amount=body.target_amount,
            colour=body.colour,
            target_date=body.target_date,
            lock_until=body.lock_until,
        )
    except PocketError as exc:
        await idem.release_in_flight(user_id=str(user.id), key=idem_key)
        raise _http(exc) from None
    out = success({"pocket": pocket_body(pocket)}, request_id=_rid(request))
    await idem.store(
        user_id=str(user.id),
        key=idem_key,
        request_hash=req_hash,
        response_status=201,
        response_body=out,
    )
    return out


@router.patch("/{pocket_id}", response_model=None)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def update_pocket(
    request: Request,
    pocket_id: UUID,
    body: PocketUpdateRequest,
    user: User = Depends(require_full_auth_gates),
    svc: PocketService = Depends(get_pocket_service),
):
    fields = body.model_dump(exclude_unset=True)
    try:
        pocket = svc.update(user.id, pocket_id, **fields)
    except PocketError as exc:
        raise _http(exc) from None
    return success({"pocket": pocket_body(pocket)}, request_id=_rid(request))


# ── free lock ────────────────────────────────────────────────────────────────


@router.post("/{pocket_id}/lock", response_model=None)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def lock_pocket(
    request: Request,
    pocket_id: UUID,
    body: PocketLockRequest,
    user: User = Depends(require_full_auth_gates),
    svc: PocketService = Depends(get_pocket_service),
):
    """Lock a pocket until a day (``until``, ``YYYY-MM-DD``). Free; no PIN."""
    try:
        pocket = svc.set_lock(user.id, pocket_id, body.until)
    except PocketError as exc:
        raise _http(exc) from None
    return success({"pocket": pocket_body(pocket)}, request_id=_rid(request))


@router.post("/{pocket_id}/lock/break", response_model=None)
@limiter.limit("6/minute", key_func=per_user_or_ip)
async def break_pocket_lock(
    request: Request,
    pocket_id: UUID,
    user: User = Depends(require_full_auth_gates),
    svc: PocketService = Depends(get_pocket_service),
):
    """Start breaking the lock: the money is movable 48 hours later. Free."""
    try:
        pocket = svc.request_break(user.id, pocket_id)
    except PocketError as exc:
        raise _http(exc) from None
    return success({"pocket": pocket_body(pocket)}, request_id=_rid(request))


@router.delete("/{pocket_id}/lock/break", response_model=None)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def cancel_pocket_lock_break(
    request: Request,
    pocket_id: UUID,
    user: User = Depends(require_full_auth_gates),
    svc: PocketService = Depends(get_pocket_service),
):
    """Keep the lock: cancel a break that has not finished."""
    try:
        pocket = svc.cancel_break(user.id, pocket_id)
    except PocketError as exc:
        raise _http(exc) from None
    return success({"pocket": pocket_body(pocket)}, request_id=_rid(request))


# ── money moves ──────────────────────────────────────────────────────────────


@router.post(
    "/{pocket_id}/deposits",
    response_model=None,
    status_code=201,
    dependencies=[Depends(require_supported_app)],
)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def deposit(
    request: Request,
    pocket_id: UUID,
    body: PocketDepositRequest,
    idem_key: str = Depends(require_idempotency_key),
    user: User = Depends(require_full_auth_gates),
    _pin_token: str = Depends(require_pin_token),
    svc: PocketService = Depends(get_pocket_service),
    db: Session = Depends(get_db),
):
    """Add money (PIN: ``X-Pin-Token``, decision P3). A retry with the same
    ``Idempotency-Key`` returns the first result without moving money again."""
    try:
        res = await svc.deposit(user.id, pocket_id, body.amount, key=idem_key)
    except PocketError as exc:
        raise _http(exc) from None
    return success(_move_body(db, user.id, res), request_id=_rid(request))


@router.post(
    "/{pocket_id}/withdrawals",
    response_model=None,
    status_code=201,
    dependencies=[Depends(require_supported_app)],
)
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def withdraw(
    request: Request,
    pocket_id: UUID,
    body: PocketWithdrawRequest | None = None,
    idem_key: str = Depends(require_idempotency_key),
    user: User = Depends(require_full_auth_gates),
    svc: PocketService = Depends(get_pocket_service),
    db: Session = Depends(get_db),
):
    """Move money back to the balance. No PIN (decision P3): the money stays
    in the account and every way of spending it asks for the PIN. ``amount``
    left out (or no body) moves everything (P4)."""
    amount = body.amount if body is not None else None
    try:
        res = await svc.withdraw(user.id, pocket_id, amount, key=idem_key)
    except PocketError as exc:
        raise _http(exc) from None
    return success(_move_body(db, user.id, res), request_id=_rid(request))


@router.delete("/{pocket_id}", response_model=None, dependencies=[Depends(require_supported_app)])
@limiter.limit("30/minute", key_func=per_user_or_ip)
async def delete_pocket(
    request: Request,
    pocket_id: UUID,
    user: User = Depends(require_full_auth_gates),
    svc: PocketService = Depends(get_pocket_service),
    db: Session = Depends(get_db),
):
    """Delete a pocket (P8): its money goes back to the balance first."""
    try:
        res = await svc.close(user.id, pocket_id)
    except PocketError as exc:
        raise _http(exc) from None
    return success(
        {
            "moved_to_balance": _money(res.moved),
            "available_balance": _shown_available(db, user.id),
            "pocket": pocket_body(res.pocket),
            "transaction": _tx_body(res.transaction),
        },
        request_id=_rid(request),
    )
