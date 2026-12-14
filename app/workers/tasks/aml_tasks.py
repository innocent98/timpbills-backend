"""AML background checks.

``run_rules`` (Task 7) runs the monitoring engine every 5 minutes.

``check_transaction_facts`` (Task 6a) runs daily and alerts when transactions of
the last 48 hours have no facts row, which means a creation path skipped
``TransactionService`` (plan section 4.2). The engine's rule R14 raises the same
finding as an alert; this daily ops email stays because it also works while
the engine is off. Counts only.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.session import SessionLocal
from app.services import transaction_facts_service as facts
from app.workers.celery_app import celery_app

_FACTS_HINT = (
    "Transactions were created without a monitoring facts row. Find the "
    "creation path that skipped TransactionService, then run "
    "scripts/backfill_transaction_facts.py --apply."
)


def ops_alert(kind: str, detail: str, *, hint: str = _FACTS_HINT) -> None:
    """ERROR log (Sentry) plus a best-effort ops email. Ids and counts only,
    never names, account numbers or amounts tied to a person."""
    log.error("ops_alert kind=%s detail=%s", kind, detail)
    try:
        from app.workers.tasks.ops_tasks import send_ops_email  # noqa: PLC0415

        send_ops_email.delay(
            subject=f"[Timpbills ops] AML check: {kind}",
            body=("An AML data check needs attention.\n\n" f"kind: {kind}\n{detail}\n\n{hint}"),
        )
    except Exception as exc:  # noqa: BLE001 - the alert must never fail the caller
        log.warning("aml ops email not queued: %s", type(exc).__name__)


def check_missing_facts(db: Session) -> int:
    missing = facts.count_missing(db)
    if missing:
        hours = int(facts.MISSING_WINDOW.total_seconds() // 3600)
        ops_alert("transaction_facts_missing", f"count={missing} window_hours={hours}")
    return missing


@celery_app.task(name="app.workers.tasks.aml_tasks.run_rules")
def run_rules() -> int:
    """``aml.run_rules`` (AML plan 4.3): the monitoring engine. Does nothing
    while ``aml_engine_mode`` is off. Returns how many alerts were raised."""
    from app.services.aml.engine import Engine  # noqa: PLC0415

    db = SessionLocal()
    try:
        return len(Engine.run(db).raised)
    finally:
        db.close()


@celery_app.task(name="app.workers.tasks.aml_tasks.check_transaction_facts")
def check_transaction_facts() -> int:
    db = SessionLocal()
    try:
        return check_missing_facts(db)
    finally:
        db.close()
