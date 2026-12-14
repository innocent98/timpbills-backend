"""Raise AML alerts (AML plan 4.3).

``AlertService.raise_alert(db, candidate, shadow)`` is the one way an alert is
written: the monitoring engine, the gate's hold rules (R04, R07) and the
screening hook (Task 10, R13) all use it.

An alert is internal: it never reaches the customer, a customer API or a
customer notification (tipping off, Global Constraints).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.aml_alert import ALERT_SEVERITIES, AmlAlert

R13_SCREENING_HIT = "R13"


def _add_business_days(start: datetime, days: int) -> datetime:
    current, added = start, 0
    while added < days:
        current += timedelta(days=1)
        if current.weekday() < 5:
            added += 1
    return current


def alert_due_at(severity: str, created_at: datetime) -> datetime:
    """Review deadline (N7): high 1 business day, medium 3 business days, low 7 days."""
    if severity == "high":
        return _add_business_days(created_at, 1)
    if severity == "medium":
        return _add_business_days(created_at, 3)
    return created_at + timedelta(days=7)


@dataclass(frozen=True)
class AlertCandidate:
    """What a rule found. ``dedupe_key`` is built by the rule from its code,
    the user and the window, so the same finding never alerts twice."""

    rule_code: str
    user_id: UUID | None
    severity: str
    dedupe_key: str
    context: dict = field(default_factory=dict)
    # The engine skips a finding while another alert with the same subject
    # (the key without its date) is younger than this. None: every key is new.
    cooldown: timedelta | None = None


class AlertService:
    @staticmethod
    def raise_alert(
        db: Session, candidate: AlertCandidate, shadow: bool, *, now: datetime | None = None
    ) -> AmlAlert:
        """Insert the alert (flushed, not committed) or return the one that
        already has this dedupe key. Safe inside the caller's transaction: the
        insert runs in its own savepoint."""
        if candidate.severity not in ALERT_SEVERITIES:
            raise ValueError(f"unknown severity {candidate.severity!r}")
        existing = db.query(AmlAlert).filter(AmlAlert.dedupe_key == candidate.dedupe_key).first()
        if existing is not None:
            return existing
        now = now or datetime.now(UTC)
        alert = AmlAlert(
            rule_code=candidate.rule_code,
            user_id=candidate.user_id,
            severity=candidate.severity,
            status="new",
            shadow=shadow,
            context=dict(candidate.context),
            dedupe_key=candidate.dedupe_key[:160],
            due_at=alert_due_at(candidate.severity, now),
            created_at=now,
        )
        try:
            with db.begin_nested():
                db.add(alert)
                db.flush()
        except IntegrityError:
            # A concurrent run raised the same finding first.
            existing = (
                db.query(AmlAlert).filter(AmlAlert.dedupe_key == candidate.dedupe_key).first()
            )
            if existing is None:
                raise
            return existing
        log.info(
            "aml_alert_raised alert=%s rule=%s severity=%s shadow=%s",
            alert.id,
            alert.rule_code,
            alert.severity,
            shadow,
        )
        return alert
