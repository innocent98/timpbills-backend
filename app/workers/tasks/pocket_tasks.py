"""Savings pockets nightly ledger check (savings pockets plan 4.3 path 7, Task P5)."""

from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.session import SessionLocal
from app.services.pocket_ledger_check import find_mismatches
from app.services.pocket_lock_sweep import sweep_lock_ready
from app.workers.celery_app import celery_app
from app.workers.tasks.aml_tasks import ops_alert

_HINT = (
    "Open GET /admin/users/{user_id}/pockets for each user named. 'total': "
    "wallets.pockets_total differs from the sum of open pockets. 'entries': a "
    "pocket balance differs from the sum of its entries. 'above_balance': more "
    "is set aside than the account holds. Nothing was changed; fix by hand "
    "after finding the cause."
)
_MAX_NAMED = 20


def check_pocket_ledger(db: Session) -> int:
    """Run the three checks; one ops alert per run naming ids only. Returns
    the number of mismatches."""
    found = find_mismatches(db)
    for m in found:
        log.error(
            "pocket_ledger_mismatch check=%s user=%s pocket=%s",
            m.kind,
            m.user_id,
            m.pocket_id or "-",
        )
    if found:
        named = " ".join(
            f"{m.kind}:user={m.user_id}" + (f":pocket={m.pocket_id}" if m.pocket_id else "")
            for m in found[:_MAX_NAMED]
        )
        ops_alert("pocket_ledger_mismatch", f"count={len(found)} {named}", hint=_HINT)
    log.info("pocket_ledger_check done mismatches=%s", len(found))
    return len(found)


@celery_app.task(name="app.workers.tasks.pocket_tasks.check_pocket_ledger")
def check_pocket_ledger_task() -> int:
    db = SessionLocal()
    try:
        return check_pocket_ledger(db)
    finally:
        db.close()


@celery_app.task(name="app.workers.tasks.pocket_tasks.sweep_pocket_lock_ready")
def sweep_pocket_lock_ready_task() -> dict:
    """Every 15 minutes: tell customers once when a locked pocket's money is
    movable (a finished break, or the lock day). Idempotent; does nothing while
    ``POCKETS_ENABLED`` is off."""
    db = SessionLocal()
    try:
        return sweep_lock_ready(db)
    finally:
        db.close()
