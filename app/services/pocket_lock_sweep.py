"""The "your money is ready" push for a pocket lock (pocket gaps, 2026-12-15).

Two moments free a locked pocket's money: a break that has run its 48 hours, and
the lock day itself (00:00 Lagos). Nothing runs at those instants, so a small
sweep on the existing Celery beat finds them and tells the customer once.

* **One push per lock.** The sweep claims the moment by writing
  ``lock_ready_notified_at`` under the pocket row lock, commits, and only then
  queues the push (at most once: a lost push is better than two). Locking the
  pocket again clears the marker for the new lock.
* **Quiet when there is nothing to say.** An empty pocket, a customer whose
  account is deleted or on hold, and a moment more than 24 hours old (the first
  run after this ships, or after the worker was down) are marked and not pushed.
* **Preferences and logs.** The push goes through the normal notification
  dispatch, so the customer's preferences, the inbox and ``notification_logs``
  apply as for every other notice.
* Does nothing while ``POCKETS_ENABLED`` is off (the lock is not enforced then).

The sweep takes only the pocket row (``SKIP LOCKED``), never the wallet row, so it
cannot sit in a lock order cycle with a move; it re-checks the lock state under
the row lock before claiming.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import PocketStatus, UserAccessState
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.user import User
from app.services import pocket_lock

Reason = Literal["break", "day"]

_BATCH = 500
_QUIET_STATES = frozenset({UserAccessState.suspended, UserAccessState.closed})


def ready_moment(pocket: SavingsPocket, now: datetime) -> tuple[Reason, datetime] | None:
    """The moment this pocket's money became movable, and why, if it has and the
    customer has not been told yet. ``None`` while locked, or once told."""
    if pocket.lock_until is None or pocket.lock_ready_notified_at is not None:
        return None
    effective = pocket.lock_break_effective_at
    if effective is not None and pocket_lock.aware(now) >= pocket_lock.aware(effective):
        return "break", pocket_lock.aware(effective)
    if pocket_lock.today_lagos(now) >= pocket.lock_until:
        return "day", pocket_lock.lock_end_instant(pocket.lock_until)
    return None


_SKIPPED: Any = object()  # not claimed by this run: held by another, or not due after all


def _candidate_ids(db: Session, now: datetime, today: date) -> list[UUID]:
    rows = (
        db.query(SavingsPocket.id)
        .filter(
            SavingsPocket.status == PocketStatus.open.value,
            SavingsPocket.lock_until.isnot(None),
            SavingsPocket.lock_ready_notified_at.is_(None),
            or_(
                SavingsPocket.lock_until <= today,
                SavingsPocket.lock_break_effective_at <= pocket_lock.aware(now),
            ),
        )
        .order_by(SavingsPocket.lock_until.asc(), SavingsPocket.id.asc())
        .limit(_BATCH)
        .all()
    )
    return [r[0] for r in rows]


def _quiet_user(db: Session, user_id: UUID) -> bool:
    user = db.get(User, user_id)
    return (
        user is None
        or user.anonymized_at is not None
        or user.deleted_at is not None
        or user.access_state in _QUIET_STATES
    )


def sweep_lock_ready(db: Session, *, now: datetime | None = None) -> dict[str, Any]:
    """Claim and send every due "ready" push. Each pocket commits on its own, so
    one bad row never stops the rest and a re-run never repeats a push."""
    report: dict[str, Any] = {
        "enabled": bool(settings.POCKETS_ENABLED),
        "sent": 0,
        "quiet": 0,
        "skipped": 0,
    }
    if not settings.POCKETS_ENABLED:
        return report
    now = pocket_lock.aware(now or datetime.now(UTC))
    today = pocket_lock.today_lagos(now)
    for pocket_id in _candidate_ids(db, now, today):
        try:
            push = _claim(db, pocket_id, now)
        except Exception as exc:  # noqa: BLE001 - one pocket never stops the sweep
            db.rollback()
            log.error(
                "pocket_lock_ready claim failed pocket=%s err=%s", pocket_id, type(exc).__name__
            )
            continue
        if push is _SKIPPED:
            report["skipped"] += 1
            continue
        if push is None:
            report["quiet"] += 1
            continue
        _send(*push)
        report["sent"] += 1
    log.info(
        "pocket_lock_ready sweep sent=%s quiet=%s skipped=%s",
        report["sent"],
        report["quiet"],
        report["skipped"],
    )
    return report


def _claim(db: Session, pocket_id: UUID, now: datetime) -> tuple[UUID, str, Reason] | None:
    """Mark the pocket's moment as handled and commit. Returns what to push,
    ``None`` when it was handled but nothing should be sent (quiet), or
    ``_SKIPPED`` when this run did not claim it (held by another run, or not due
    after all)."""
    pocket = (
        db.query(SavingsPocket)
        .filter(SavingsPocket.id == pocket_id)
        .with_for_update(skip_locked=True)
        .populate_existing()
        .first()
    )
    if pocket is None or pocket.status != PocketStatus.open.value:
        db.rollback()
        return _SKIPPED
    due = ready_moment(pocket, now)
    if due is None:
        db.rollback()
        return _SKIPPED
    reason, moment = due
    pocket.lock_ready_notified_at = now
    quiet = (
        Decimal(pocket.balance) <= 0
        or now - moment > pocket_lock.READY_PUSH_STALE
        or _quiet_user(db, pocket.user_id)
    )
    user_id, name = pocket.user_id, pocket.name
    db.commit()
    return None if quiet else (user_id, name, reason)


def _send(user_id: UUID, name: str, reason: Reason) -> None:
    from app.services.notification_service import (  # noqa: PLC0415
        NotificationEvent,
        _dispatch_safely,
    )

    # Push and inbox, no email. The name is customer text: it goes in the push
    # copy only, never in a log line.
    _dispatch_safely(
        user_id, None, NotificationEvent.pocket_lock_ready, {"name": name, "reason": reason}
    )
