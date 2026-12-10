"""Earn sweeps (C3). Each step commits per row, so partial progress is durable
and one bad row never stops the rest."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.session import SessionLocal
from app.services.earn_service import EarnService
from app.workers.celery_app import celery_app


def earn_sweep_impl(*, db: Session) -> dict[str, Any]:
    svc = EarnService(db)
    report: dict[str, Any] = {
        "reverted": svc.revert_failed_moves(),
        "reaccrued": svc.reaccrue_missed(),
        "clawbacks": svc.process_clawbacks(),
    }
    log.info("earn sweep: %s", report)
    return report


@celery_app.task(name="app.workers.tasks.earn_tasks.earn_sweep")
def earn_sweep() -> dict[str, Any]:
    db = SessionLocal()
    try:
        return earn_sweep_impl(db=db)
    finally:
        db.close()


@celery_app.task(name="app.workers.tasks.earn_tasks.earn_alarms")
def earn_alarms() -> list[str]:
    db = SessionLocal()
    try:
        return EarnService(db).check_alarms()
    finally:
        db.close()
