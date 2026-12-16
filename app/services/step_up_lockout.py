"""Step-up lockout (N18): 5 failed face checks within 15 minutes lock the
customer's step-up for 30 minutes from the fifth failure (423
``STEP_UP_LOCKED``). Read by the step-up endpoints and by the transaction gate,
so a locked customer's payment that needs a check answers 423 at once rather
than a 428 they cannot complete.

Only judged Dojah results count (``step_up_attempts`` with outcome
``failed``): Dojah being down or a result still pending is not the customer's
failure.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy.orm import Session

from app.db.models.customer_security import StepUpAttempt

MAX_FAILURES = 5
FAILURE_WINDOW = timedelta(minutes=15)
LOCK_FOR = timedelta(minutes=30)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _recent_failures(db: Session, user_id: UUID, now: datetime) -> list[datetime]:
    since = now - FAILURE_WINDOW - LOCK_FOR
    rows = (
        db.query(StepUpAttempt.created_at)
        .filter(
            StepUpAttempt.user_id == user_id,
            StepUpAttempt.outcome == "failed",
            StepUpAttempt.created_at > since,
            StepUpAttempt.created_at <= now,
        )
        .order_by(StepUpAttempt.created_at)
        .all()
    )
    return [_aware(r[0]) for r in rows]


def lock_until(db: Session, user_id: UUID, now: datetime) -> datetime | None:
    """When the current lock ends, or None when step-up is open."""
    times = _recent_failures(db, user_id, now)
    until = None
    for i in range(MAX_FAILURES - 1, len(times)):
        if times[i] - times[i - MAX_FAILURES + 1] <= FAILURE_WINDOW:
            end = times[i] + LOCK_FOR
            if end > now and (until is None or end > until):
                until = end
    return until


def attempts_left(db: Session, user_id: UUID, now: datetime) -> int:
    """Failures still allowed before the lock, counting the last 15 minutes."""
    recent = [t for t in _recent_failures(db, user_id, now) if t > now - FAILURE_WINDOW]
    return max(MAX_FAILURES - len(recent), 0)
