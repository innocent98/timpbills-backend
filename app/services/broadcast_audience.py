"""Who a broadcast may reach. Shared by the reach preview and the sender so
the number shown before sending uses the same rules as the send itself."""

from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import Select, and_, func, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.db.models._enums import UserAccessState
from app.db.models.broadcast import Broadcast, BroadcastRecipient
from app.db.models.notification_preference import NotificationPreference
from app.db.models.push_token import PushToken
from app.db.models.user import User
from app.services.broadcast_rules import PROMOTIONS_PER_WEEK

WEEK = timedelta(days=7)
_BARRED = (UserAccessState.suspended, UserAccessState.closed)


def eligible() -> tuple:
    """Accounts that may be contacted at all (spec C4)."""
    return (
        User.deleted_at.is_(None),
        User.anonymized_at.is_(None),
        User.is_active.is_(True),
        User.access_state.notin_(_BARRED),
    )


def is_eligible(user: User | None) -> bool:
    return (
        user is not None
        and user.deleted_at is None
        and user.anonymized_at is None
        and bool(user.is_active)
        and user.access_state not in _BARRED
    )


def opted_in_to_promotions() -> ColumnElement[bool]:
    return User.id.in_(
        select(NotificationPreference.user_id).where(NotificationPreference.promotions.is_(True))
    )


def at_weekly_limit(now: datetime, *, excluding: UUID | None = None) -> Select:
    """Users who already got the maximum number of promotions in the last 7 days."""
    query = (
        select(BroadcastRecipient.user_id)
        .join(Broadcast, Broadcast.id == BroadcastRecipient.broadcast_id)
        .where(Broadcast.type == "promotion", BroadcastRecipient.claimed_at > now - WEEK)
        .group_by(BroadcastRecipient.user_id)
        .having(func.count() >= PROMOTIONS_PER_WEEK)
    )
    if excluding is not None:
        query = query.where(BroadcastRecipient.broadcast_id != excluding)
    return query


def reach(db: Session, type_: str, *, now: datetime) -> dict:
    base = eligible()
    total = db.query(func.count(User.id)).filter(*base).scalar() or 0
    not_opted_in = limited = 0
    audience = base
    announcements_off = select(NotificationPreference.user_id).where(
        NotificationPreference.announcements.is_(False)
    )
    push_filter = User.id.notin_(announcements_off)
    if type_ == "promotion":
        opted = and_(*base, opted_in_to_promotions())
        opted_count = db.query(func.count(User.id)).filter(opted).scalar() or 0
        not_opted_in = total - opted_count
        capped = User.id.in_(at_weekly_limit(now))
        limited = db.query(func.count(User.id)).filter(opted, capped).scalar() or 0
        audience = (*base, opted_in_to_promotions(), User.id.notin_(at_weekly_limit(now)))
        total = opted_count - limited
        push_filter = User.id.is_not(None)
    push_users, devices = (
        db.query(func.count(func.distinct(PushToken.user_id)), func.count(PushToken.id))
        .join(User, User.id == PushToken.user_id)
        .filter(*audience, push_filter)
        .one()
    )
    return {
        "recipients": total,
        "push_recipients": push_users or 0,
        "devices": devices or 0,
        "not_opted_in": not_opted_in,
        "weekly_limit_reached": limited,
    }
