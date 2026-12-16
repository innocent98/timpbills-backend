"""The caller's in-app notifications inbox (UI gap 16).

Rows are written by ``NotificationService.dispatch`` (``record``); the API
reads them newest first with an opaque keyset cursor, counts unread ones and
marks them read. Every query filters on ``user_id``: a foreign or unknown id
behaves exactly like a missing one.
"""

import base64
import binascii
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.db.models.inbox_notification import InboxNotification

_MAX_CURSOR_LEN = 200


class CursorInvalid(Exception):
    """The cursor was not one this API issued."""


def _encode(row: InboxNotification) -> str:
    raw = f"{row.created_at.isoformat()}|{row.id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode(cursor: str) -> tuple[datetime, UUID]:
    if not cursor or len(cursor) > _MAX_CURSOR_LEN:
        raise CursorInvalid
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        when, _, ident = raw.partition("|")
        return datetime.fromisoformat(when), UUID(ident)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise CursorInvalid from None


class InboxService:
    def __init__(self, db: Session) -> None:
        self._db = db

    def record(
        self, *, user_id, event: str, title: str, body: str, reference: str | None
    ) -> InboxNotification:
        row = InboxNotification(
            user_id=user_id,
            event=event[:64],
            title=title[:200],
            body=body,
            reference=(reference or None) and reference[:128],
        )
        self._db.add(row)
        self._db.commit()
        return row

    def page(
        self, user_id, *, limit: int, cursor: str | None
    ) -> tuple[list[InboxNotification], str | None]:
        """Up to ``limit`` rows older than ``cursor`` (newest first) and the
        cursor for the next page, ``None`` when there is no more."""
        q = self._db.query(InboxNotification).filter(InboxNotification.user_id == user_id)
        if cursor is not None:
            when, ident = _decode(cursor)
            q = q.filter(
                or_(
                    InboxNotification.created_at < when,
                    and_(InboxNotification.created_at == when, InboxNotification.id < ident),
                )
            )
        rows = (
            q.order_by(InboxNotification.created_at.desc(), InboxNotification.id.desc())
            .limit(limit + 1)
            .all()
        )
        more = len(rows) > limit
        rows = rows[:limit]
        return rows, (_encode(rows[-1]) if more else None)

    def unread_count(self, user_id) -> int:
        return (
            self._db.query(func.count(InboxNotification.id))
            .filter(InboxNotification.user_id == user_id, InboxNotification.read_at.is_(None))
            .scalar()
            or 0
        )

    def _own(self, user_id, notification_id) -> InboxNotification | None:
        return (
            self._db.query(InboxNotification)
            .filter(
                InboxNotification.id == notification_id,
                InboxNotification.user_id == user_id,
            )
            .one_or_none()
        )

    def mark_read(self, user_id, notification_id) -> InboxNotification | None:
        """Mark one of the caller's rows read. Idempotent: the first read time
        stays. ``None`` when the row is not the caller's (or does not exist)."""
        row = self._own(user_id, notification_id)
        if row is None:
            return None
        if row.read_at is None:
            row.read_at = datetime.now(UTC)
            self._db.commit()
        return row

    def mark_all_read(self, user_id) -> int:
        """Mark every unread row of the caller read; returns how many changed."""
        changed = (
            self._db.query(InboxNotification)
            .filter(InboxNotification.user_id == user_id, InboxNotification.read_at.is_(None))
            .update({InboxNotification.read_at: datetime.now(UTC)}, synchronize_session=False)
        )
        self._db.commit()
        return changed
