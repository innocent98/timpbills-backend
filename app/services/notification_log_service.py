"""Audit-log writer for every notification channel send. Best-effort:
a logging failure must never break the send it's recording, so callers
wrap writes defensively (the service itself just does the DB work)."""
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.notification_log import (
    NotificationChannel,
    NotificationLog,
    NotificationLogStatus,
)


class NotificationLogService:
    def __init__(self, *, db: Session) -> None:
        self._db = db

    def record_pending(
        self, *, user_id, event: str, channel: NotificationChannel, provider: str
    ) -> NotificationLog:
        row = NotificationLog(
            user_id=user_id,
            event=event,
            channel=channel,
            status=NotificationLogStatus.pending,
            provider=provider,
        )
        self._db.add(row)
        self._db.commit()
        self._db.refresh(row)
        return row

    def mark_sent(
        self, row: NotificationLog, *, provider_reference: str | None = None
    ) -> None:
        row.status = NotificationLogStatus.sent
        row.sent_at = datetime.now(UTC)
        if provider_reference:
            row.provider_reference = provider_reference
        self._db.commit()

    def mark_failed(self, row: NotificationLog, *, error: str) -> None:
        row.status = NotificationLogStatus.failed
        row.error = error[:2000]
        self._db.commit()

    def record_delivery_report(self, *, message_id: str, raw_status: str) -> bool:
        """Apply a Termii delivery report to the SMS row sent under ``message_id``.

        Returns True when a row was matched. The report only ever refines a send
        the provider already accepted: ``delivered`` is final (a late "sent" or
        "failed" never downgrades it), a later ``delivered`` repairs an earlier
        failure (carriers report late), and non-terminal statuses are recorded
        only while nothing better is known. Replays are idempotent.
        """
        row = self._db.execute(
            select(NotificationLog)
            .where(
                NotificationLog.provider == "termii",
                NotificationLog.channel == NotificationChannel.sms,
                NotificationLog.provider_reference == message_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalars().first()
        if row is None:
            return False

        norm = " ".join(raw_status.lower().split())
        if norm == "delivered":
            if row.delivery_status != "delivered":
                row.delivery_status = "delivered"
                row.delivered_at = datetime.now(UTC)
                if row.status == NotificationLogStatus.failed and (row.error or "").startswith(
                    "delivery:"
                ):
                    row.status = NotificationLogStatus.sent
                    row.error = None
        elif norm in _FAILED_STATUSES or norm.startswith("dnd active"):
            if row.delivery_status != "delivered":
                row.delivery_status = "failed"
                row.status = NotificationLogStatus.failed
                row.error = f"delivery: {raw_status.strip()}"[:2000]
                log.warning(
                    "termii: delivery failed message_id=%s status=%s", message_id, raw_status,
                )
        elif norm in _SENT_STATUSES:
            if row.delivery_status is None:
                row.delivery_status = "sent"
        else:
            log.warning("termii: unknown delivery status message_id=%s status=%s", message_id, raw_status)
        self._db.commit()
        return True


_FAILED_STATUSES = frozenset({"message failed", "failed", "rejected", "expired"})
_SENT_STATUSES = frozenset({"message sent", "sent"})
