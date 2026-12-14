"""Suspending a business and freezing its account (business plan 4.7, Review
Focus 5; Task B6).

A business is suspended while compliance holds it (``compliance_suspended_at``)
or its owner is suspended or closed. An owner who is only restricted keeps the
business receiving.

Two steps:

1. ``apply_state`` moves the business to or from ``suspended`` in the caller's
   transaction. A suspended business cannot be paid from that commit, and its
   account mirror reads ``frozen``.
2. ``converge`` makes Anchor agree, the same contract as
   ``anchor_freeze_service.converge``: it claims a freeze only when we placed
   it (``compliance_frozen_at``), lifts only our own, keeps the mirror frozen
   while anyone else's freeze stands, and never raises for an Anchor failure.
   It holds the account row lock across the call, so two runs for one business
   cannot interleave.

Run after every change of the owner's access, after an admin suspend or
reactivate, and daily.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import BusinessAccountStatus, BusinessActorType
from app.db.models._enums import BusinessStatus as S
from app.db.models.business import FINISHED_STATUSES, Business
from app.db.models.business_account import BusinessAccount
from app.db.models.user import User
from app.services.anchor_freeze_service import (
    FREEZE_STATES,
    anchor_freeze_reason,
    is_our_description,
    ops_alert,
)
from app.services.business_state import transition

SUSPENDABLE = frozenset({S.verified.value, S.active.value, S.under_review.value})
OWNER_REASON = "owner_suspended"
COMPLIANCE_REASON = "compliance_suspended"
LIFTED_REASON = "suspension_lifted"


def owner_blocks(owner: User | None) -> bool:
    return owner is None or owner.access_state in FREEZE_STATES or owner.anonymized_at is not None


def lock_business(db: Session, business_id: UUID) -> Business | None:
    return (
        db.query(Business)
        .filter(Business.id == business_id)
        .populate_existing()
        .with_for_update()
        .first()
    )


def _lock_account(db: Session, business_id: UUID) -> BusinessAccount | None:
    return (
        db.query(BusinessAccount)
        .filter(BusinessAccount.business_id == business_id)
        .populate_existing()
        .with_for_update()
        .first()
    )


def apply_state(db: Session, b: Business) -> bool:
    """Bring ``status`` in line with the compliance hold and the owner. The
    caller holds the business row lock and commits. True when it moved."""
    owner = db.query(User).filter(User.id == b.owner_user_id).populate_existing().first()
    want = b.compliance_suspended_at is not None or owner_blocks(owner)
    moved = False
    if want and b.status in SUSPENDABLE:
        b.suspended_from = b.status
        transition(
            db,
            b,
            S.suspended,
            actor_type=BusinessActorType.system,
            reason_code=(COMPLIANCE_REASON if b.compliance_suspended_at else OWNER_REASON),
        )
        moved = True
    elif not want and b.status == S.suspended.value:
        back_to = S(b.suspended_from or S.active.value)
        # Its account opened meanwhile: nothing would move it on from verified.
        if back_to == S.verified and _lock_account(db, b.id) is not None:
            back_to = S.active
        transition(
            db,
            b,
            back_to,
            actor_type=BusinessActorType.system,
            reason_code=LIFTED_REASON,
        )
        b.suspended_from = None
        moved = True
    if b.status == S.suspended.value:
        acct = _lock_account(db, b.id)
        if acct is not None and acct.status == BusinessAccountStatus.active.value:
            acct.status = BusinessAccountStatus.frozen.value
    db.flush()
    return moved


async def converge(db: Session, client: Any, business_id: UUID) -> str:
    """Steps 1 and 2 for one business. Commits. Returns what happened."""
    b = lock_business(db, business_id)
    if b is None:
        db.rollback()
        return "missing"
    apply_state(db, b)
    db.commit()

    acct = _lock_account(db, business_id)
    if acct is None or acct.status == BusinessAccountStatus.closed.value:
        db.commit()
        return "no_account"
    b = db.query(Business).filter(Business.id == business_id).populate_existing().one()
    owner_id, deposit_id = b.owner_user_id, acct.anchor_deposit_account_id
    want_frozen = b.status in (S.suspended.value, S.closed.value)
    reason = b.compliance_suspend_reason or "other"
    try:
        if want_frozen:
            acct.status = BusinessAccountStatus.frozen.value
            froze = await client.freeze_account(
                deposit_id,
                f"aml_business_{reason}",
                freeze_reason=anchor_freeze_reason(b.compliance_suspend_reason),
            )
            if froze or acct.compliance_frozen_at is not None:
                acct.compliance_frozen_at = acct.compliance_frozen_at or datetime.now(UTC)
                db.commit()
                return "frozen"
            # "Already frozen" with no claim of ours: ours if it carries our
            # description (a lost answer), else someone else's to lift.
            _frozen, desc = await client.get_account_freeze(deposit_id)
            if is_our_description(desc):
                acct.compliance_frozen_at = datetime.now(UTC)
                db.commit()
                return "frozen"
            db.commit()
            ops_alert("business_frozen_elsewhere", owner_id, f"business_id={business_id}")
            return "frozen_elsewhere"
        if acct.status == BusinessAccountStatus.frozen.value or acct.compliance_frozen_at:
            frozen, desc = await client.get_account_freeze(deposit_id)
            if frozen and not is_our_description(desc):
                acct.compliance_frozen_at = None
                acct.status = BusinessAccountStatus.frozen.value
                db.commit()
                ops_alert("business_frozen_elsewhere", owner_id, f"business_id={business_id}")
                return "frozen_elsewhere"
            if frozen:
                await client.unfreeze_account(deposit_id)
            acct.compliance_frozen_at = None
            acct.status = BusinessAccountStatus.active.value
            db.commit()
            return "unfrozen"
        db.commit()
        return "unchanged"
    except Exception as exc:  # noqa: BLE001 - alerted, retried by the daily run
        db.rollback()
        code = f"{type(exc).__name__}:{getattr(exc, 'status', '')}"[:64]
        ops_alert(
            "business_freeze_failed" if want_frozen else "business_unfreeze_failed",
            owner_id,
            f"business_id={business_id} {code}",
        )
        return "failed"


def businesses_of(db: Session, user_id: UUID) -> list[UUID]:
    return [
        r.id
        for r in db.query(Business.id).filter(
            Business.owner_user_id == user_id, Business.status.notin_(FINISHED_STATUSES)
        )
    ]


def due_for_converge(db: Session) -> list[UUID]:
    """Everything suspended or frozen, or that should be: the daily run."""
    rows = (
        db.query(Business.id)
        .join(User, User.id == Business.owner_user_id)
        .outerjoin(BusinessAccount, BusinessAccount.business_id == Business.id)
        .filter(
            or_(
                Business.status == S.suspended.value,
                Business.compliance_suspended_at.is_not(None),
                BusinessAccount.status == BusinessAccountStatus.frozen.value,
                BusinessAccount.compliance_frozen_at.is_not(None),
                Business.status.in_(SUSPENDABLE)
                & (User.access_state.in_(FREEZE_STATES) | User.anonymized_at.is_not(None)),
            )
        )
        .all()
    )
    return [r.id for r in rows]


def enqueue_sync(user_id: Any) -> None:
    """Queue after an access change commits. Never raises: the daily run
    repairs a missed one, and the payment check reads the owner live."""
    try:
        from app.workers.tasks.business_tasks import sync_business_freeze  # noqa: PLC0415

        sync_business_freeze.delay(str(user_id))
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "business freeze sync not queued user_id=%s err=%s", user_id, type(exc).__name__
        )


def enqueue_business(business_id: Any) -> None:
    try:
        from app.workers.tasks.business_tasks import sync_business_account  # noqa: PLC0415

        sync_business_account.delay(str(business_id))
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "business account sync not queued id=%s err=%s", business_id, type(exc).__name__
        )
