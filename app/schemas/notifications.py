"""Response shapes for the in-app notifications inbox (UI gap 16)."""

from datetime import datetime

from pydantic import BaseModel


class InboxNotificationOut(BaseModel):
    id: str
    # NotificationEvent value; the same string as the push payload's data.event.
    type: str
    title: str
    body: str
    # Deep-link key (transaction / request reference); same as push data.reference.
    reference: str | None
    # App screen to open (broadcasts only); null otherwise.
    destination: str | None
    read: bool
    read_at: datetime | None
    created_at: datetime

    @classmethod
    def of(cls, row) -> "InboxNotificationOut":
        return cls(
            id=str(row.id),
            type=row.event,
            title=row.title,
            body=row.body,
            reference=row.reference,
            destination=row.destination,
            read=row.read_at is not None,
            read_at=row.read_at,
            created_at=row.created_at,
        )


class InboxPage(BaseModel):
    notifications: list[InboxNotificationOut]
    unread_count: int
    next_cursor: str | None


class UnreadCount(BaseModel):
    unread_count: int


class MarkedRead(BaseModel):
    notification: InboxNotificationOut
    unread_count: int


class MarkedAllRead(BaseModel):
    marked: int
    unread_count: int
