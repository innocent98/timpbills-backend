"""Admin read of a user's savings pockets (savings pockets plan 4.4, Task P5).

``GET /admin/users/{user_id}/pockets``: every pocket (open and deleted) with its
newest entries, read only, permission ``users.view``. Pocket names are shown
(support may need them). Reading it is an audited event, like the profile.

No spendable figure is returned: that would subtract every wallet hold, and
roles that may not see holds (support) could then infer a silent one. The view
gives ``balance`` and ``pockets_total`` only, plus a per pocket check that the
balance matches the entries (the nightly check, for one user).
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.api.deps import get_db, require_permission
from app.db.models._enums import PocketEntryKind, PocketStatus
from app.db.models.admin_user import AdminUser
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.savings_pocket_entry import SavingsPocketEntry
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services.admin_audit_service import AdminAuditService
from app.services.pocket_service import lock_state_of
from app.utils.responses import success

router = APIRouter(prefix="/admin", tags=["admin-pockets"])


def _money(value: object) -> str:
    return str(Decimal(value or 0).quantize(Decimal("0.01")))


def _iso(dt) -> str | None:
    return dt.isoformat() if dt is not None else None


@router.get("/users/{user_id}/pockets", response_model=None)
async def admin_user_pockets(
    user_id: str,
    request: Request,
    admin: Annotated[AdminUser, Depends(require_permission("users.view"))],
    db: Annotated[Session, Depends(get_db)],
    entries: int = Query(default=50, ge=1, le=200, description="Newest entries per pocket"),
):
    """404 ``USER_NOT_FOUND`` on an unknown or non UUID id (not audited)."""
    try:
        uid = UUID(user_id)
    except ValueError:
        uid = None
    if uid is None or db.query(User.id).filter(User.id == uid).first() is None:
        raise HTTPException(
            status_code=404, detail={"code": "USER_NOT_FOUND", "message": "User not found"}
        )

    wallet = db.query(Wallet.balance, Wallet.pockets_total).filter(Wallet.user_id == uid).first()
    pockets = (
        db.query(SavingsPocket)
        .filter(SavingsPocket.user_id == uid)
        .order_by(SavingsPocket.created_at.asc(), SavingsPocket.id.asc())
        .all()
    )
    signed = case(
        (SavingsPocketEntry.kind == PocketEntryKind.deposit.value, SavingsPocketEntry.amount),
        else_=-SavingsPocketEntry.amount,
    )
    nets = dict(
        db.query(SavingsPocketEntry.pocket_id, func.coalesce(func.sum(signed), 0))
        .filter(SavingsPocketEntry.user_id == uid)
        .group_by(SavingsPocketEntry.pocket_id)
        .all()
    )
    out = []
    now = datetime.now(UTC)
    open_total = Decimal("0")
    for p in pockets:
        if p.status == PocketStatus.open.value:
            open_total += Decimal(p.balance)
        rows = (
            db.query(SavingsPocketEntry, Transaction.reference)
            .outerjoin(Transaction, Transaction.id == SavingsPocketEntry.transaction_id)
            .filter(SavingsPocketEntry.pocket_id == p.id)
            .order_by(SavingsPocketEntry.created_at.desc(), SavingsPocketEntry.id.desc())
            .limit(entries)
            .all()
        )
        out.append(
            {
                "id": str(p.id),
                "name": p.name,
                "colour": p.colour,
                "status": p.status,
                "balance": _money(p.balance),
                "target_amount": _money(p.target_amount),
                "entries_total": _money(nets.get(p.id, 0)),
                "matches_entries": Decimal(p.balance) == Decimal(nets.get(p.id, 0)),
                "goal_reached_at": _iso(p.goal_reached_at),
                # Why a customer cannot move money back (the free lock).
                "lock_state": lock_state_of(p, now).value,
                "lock_until": p.lock_until.isoformat() if p.lock_until else None,
                "lock_break_ready_at": _iso(p.lock_break_effective_at),
                "created_at": _iso(p.created_at),
                "closed_at": _iso(p.closed_at),
                "entries": [
                    {
                        "id": str(e.id),
                        "kind": e.kind,
                        "amount": _money(e.amount),
                        "pocket_balance_after": _money(e.pocket_balance_after),
                        "reference": ref,
                        "created_at": _iso(e.created_at),
                    }
                    for e, ref in rows
                ],
            }
        )

    pockets_total = Decimal(wallet[1] or 0) if wallet is not None else Decimal("0")
    balance = Decimal(wallet[0] or 0) if wallet is not None else Decimal("0")
    data = {
        "user_id": str(uid),
        "balance": _money(balance),
        "pockets_total": _money(pockets_total),
        "open_pockets_total": _money(open_total),
        "total_matches_pockets": pockets_total == open_total,
        "within_balance": pockets_total <= balance,
        "pockets": out,
    }
    # Pocket names and amounts are the customer's: the view is an audited event.
    try:
        AdminAuditService.record(
            db,
            actor=admin,
            action="user.pockets_view",
            target_type="user",
            target_id=str(uid),
            request=request,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return success(data, request_id=getattr(request.state, "request_id", None))
