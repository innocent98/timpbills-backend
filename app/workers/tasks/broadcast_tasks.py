"""Broadcast delivery, on the ``broadcasts`` queue only (see ``celery_app``)."""

from app.core.logger import log
from app.db.session import SessionLocal
from app.integrations.push.factory import select_push_client
from app.services.broadcast_sender import BroadcastSender
from app.workers.celery_app import celery_app
from app.workers.tasks.notification_tasks import _run_async


@celery_app.task(name="app.workers.tasks.broadcast_tasks.run_broadcasts", ignore_result=True)
def run_broadcasts() -> int:
    """Send what is due for up to 50 seconds; the next tick carries on."""
    db = SessionLocal()
    try:
        handled = _run_async(BroadcastSender(db, select_push_client()).run())
        if handled:
            log.info("broadcast run handled %s recipient(s)", handled)
        return handled
    finally:
        db.close()


def enqueue_run() -> None:
    run_broadcasts.delay()
