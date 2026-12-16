"""R14 system health: is monitoring itself seeing everything?

No customer behind these: transactions with no monitoring facts row, an Anchor
freeze that does not match the access state, and a gap in engine runs.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta

from pydantic import Field
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import User
from app.services import transaction_facts_service as facts
from app.services.aml.alert_service import AlertCandidate
from app.services.aml.rules.base import Rule, RuleParams, Window
from app.services.anchor_freeze_service import FREEZE_STATES

# A freeze call is queued right after the change commits; give it time.
_IN_FLIGHT = timedelta(minutes=15)


class HealthParams(RuleParams):
    cursor_max_age_minutes: int = Field(default=15, ge=6, le=1440)


class Health(Rule):
    code = "R14"
    name = "Monitoring health"
    description = "Missing monitoring data, freeze mismatches, or the engine falling behind."
    params_model = HealthParams
    default_severity = "high"

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: HealthParams = window.params

        def finding(check: str, context: dict) -> AlertCandidate:
            return window.candidate(
                user_id=None,
                subject=check,
                at=window.now,
                cooldown=timedelta(hours=24),
                context={"check": check, **context},
            )

        missing = facts.count_missing(db, now=window.now)
        if missing:
            yield finding("missing_facts", {"count": missing})

        previous = window.previous_cursor
        if previous and window.now - previous > timedelta(minutes=p.cursor_max_age_minutes):
            minutes = int((window.now - previous).total_seconds() // 60)
            yield finding("engine_gap", {"minutes_since_last_full_run": minutes})

        if settings.ANCHOR_ENABLED:
            frozen_states = list(FREEZE_STATES)
            mismatched = (
                db.query(AnchorAccount.user_id)
                .join(User, User.id == AnchorAccount.user_id)
                .filter(
                    AnchorAccount.deposit_account_id.isnot(None),
                    AnchorAccount.status != AnchorAccountStatus.frozen,
                    User.anonymized_at.is_(None),
                    User.updated_at < window.now - _IN_FLIGHT,
                    or_(
                        AnchorAccount.compliance_freeze_error.isnot(None),
                        and_(
                            User.access_state.in_(frozen_states),
                            AnchorAccount.compliance_frozen_at.is_(None),
                        ),
                        and_(
                            User.access_state.notin_(frozen_states),
                            AnchorAccount.compliance_frozen_at.isnot(None),
                        ),
                    ),
                )
                .count()
            )
            if mismatched:
                yield finding("freeze_mismatch", {"count": mismatched})
