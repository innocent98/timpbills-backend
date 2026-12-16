"""The daily business review run (business plan B13 and 4.7, Task B6).

For every live business: recompute the risk rating (it only ever raises), give
a verified one without a review date its first one, and open the reviews that
are due. Opening a review screens the officers and the name again and raises
one R20 alert on the owner per due date; compliance closes it with
``complete-review``. The queue shows the business as overdue until then.

Runs whatever the business switches say: a business that exists is still
reviewed with the framework off.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import BusinessStatus as S
from app.db.models.business import FINISHED_STATUSES, Business
from app.services import business_freeze_service as freeze
from app.services import business_risk_service as risk
from app.services import business_screening as screening
from app.services.aml.alert_service import AlertCandidate, AlertService

REVIEW_RULE = "R20"
# Verified once: these carry a review date.
REVIEWED = (S.verified.value, S.active.value, S.under_review.value, S.suspended.value)


def _open_review(db: Session, b: Business, now: datetime) -> bool:
    """One alert per due date; the screening runs only when it is opened."""
    due = risk._aware(b.next_review_at)
    key = f"{REVIEW_RULE}:business:{b.id.hex}:{due.date().isoformat()}"
    from app.db.models.aml_alert import AmlAlert  # noqa: PLC0415

    if db.query(AmlAlert.id).filter(AmlAlert.dedupe_key == key).first() is not None:
        return False
    screening.screen_all(db, b, now=now)
    risk.apply_rules(db, b, now=now)
    AlertService.raise_alert(
        db,
        AlertCandidate(
            rule_code=REVIEW_RULE,
            user_id=b.owner_user_id,
            severity="medium",
            dedupe_key=key,
            context={"business_id": str(b.id), "review_due": due.date().isoformat()},
        ),
        shadow=False,
        now=now,
    )
    return True


def review_one(db: Session, business_id: UUID, now: datetime) -> dict[str, int]:
    """Commits. Returns what it did."""
    done = {"raised": 0, "scheduled": 0, "reviews": 0}
    b = freeze.lock_business(db, business_id)
    if b is None or b.status in FINISHED_STATUSES:
        db.rollback()
        return done
    done["raised"] = int(risk.apply_rules(db, b, now=now))
    if b.status in REVIEWED:
        if b.next_review_at is None:
            risk.schedule_first_review(b, now=now)
            done["scheduled"] = 1
        elif risk._aware(b.next_review_at) <= now:
            done["reviews"] = int(_open_review(db, b, now))
    db.commit()
    return done


def run_daily(db: Session, *, now: datetime | None = None) -> dict[str, int]:
    """One business failing does not stop the others."""
    now = now or datetime.now(UTC)
    ids = [
        r.id
        for r in db.query(Business.id)
        .filter(Business.status.notin_(FINISHED_STATUSES), Business.status != S.draft.value)
        .order_by(Business.created_at)
        .all()
    ]
    totals = {"checked": 0, "raised": 0, "scheduled": 0, "reviews": 0, "failed": 0}
    for business_id in ids:
        try:
            for key, value in review_one(db, business_id, now).items():
                totals[key] += value
            totals["checked"] += 1
        except Exception as exc:  # noqa: BLE001 (isolate one business)
            db.rollback()
            totals["failed"] += 1
            log.warning("business review: failed id=%s err=%s", business_id, type(exc).__name__)
    return totals
