"""Ops alert email: a plain-text message to ``settings.OPS_ALERT_EMAIL``, or to
the compliance mailbox (``COMPLIANCE_ALERT_EMAIL``, falling back to ops).

Best effort by design: an alert channel that can fail the request which raised
the alert would be worse than no channel. Callers pass ids and enums only (no
names, notes, phones or account numbers); the ERROR log line a caller emits
alongside stays the primary signal (Sentry).
"""

from app.core.config import settings
from app.core.logger import log
from app.workers.celery_app import celery_app
from app.workers.tasks.notification_tasks import _run_async


@celery_app.task(name="app.workers.tasks.ops_tasks.send_ops_email")
def send_ops_email(*, subject: str, body: str) -> None:
    _send((settings.OPS_ALERT_EMAIL or "").strip(), subject, body)


@celery_app.task(name="app.workers.tasks.ops_tasks.send_compliance_email")
def send_compliance_email(*, subject: str, body: str) -> None:
    to = (settings.COMPLIANCE_ALERT_EMAIL or "").strip()
    _send(to or (settings.OPS_ALERT_EMAIL or "").strip(), subject, body)


def _send(to: str, subject: str, body: str) -> None:
    """``to`` may hold several addresses separated by commas; each gets its own
    mail, so one bad address never blocks the others."""
    addresses = [a.strip() for a in to.split(",") if a.strip()]
    if not addresses:
        return
    from app.integrations.email.factory import select_email_client  # noqa: PLC0415

    for address in addresses:
        try:
            client = select_email_client()
            _run_async(
                client.send_text(to=address, subject=subject, html=_as_html(body), text=body)
            )
        except Exception as exc:  # noqa: BLE001 - ops mail must never raise
            log.warning("ops email failed: {}", exc)


def _as_html(body: str) -> str:
    from html import escape  # noqa: PLC0415

    return '<pre style="font-family:monospace">' + escape(body) + "</pre>"
