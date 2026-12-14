"""The AML rules the transaction gate asks before money leaves (N6).

Active only when the engine mode is ``live`` and the rule row is enabled with
action ``hold``. The gate runs each one inside a savepoint and FAILS OPEN: an
error here lets the payment through with an ops alert.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.aml_rule import AmlRule
from app.services.aml.alert_service import AlertCandidate, AlertService
from app.services.aml.engine import engine_mode
from app.services.aml.rules import REGISTRY
from app.services.aml.rules.base import LAGOS, naira


class AmlHoldRule:
    def __init__(self, code: str) -> None:
        self.code = code

    def should_hold(
        self,
        db: Session,
        *,
        user_id: UUID,
        rail: str,
        amount: Decimal,
        counterparty_key: str | None,
        now: datetime,
    ) -> bool:
        if engine_mode(db) != "live":
            return False
        row = db.get(AmlRule, self.code)
        if row is None or not row.enabled or row.action != "hold":
            return False
        rule = REGISTRY[self.code]
        context = rule.hold_finding(
            db,
            rule.params_model.model_validate(row.params),
            user_id=user_id,
            rail=rail,
            amount=amount,
            counterparty_key=counterparty_key,
            now=now,
        )
        if context is None:
            return False
        # One alert per held payment (user, rail, amount, recipient) per day.
        what = hashlib.sha256(f"{rail}|{amount}|{counterparty_key}".encode()).hexdigest()[:16]
        try:
            AlertService.raise_alert(
                db,
                AlertCandidate(
                    rule_code=self.code,
                    user_id=user_id,
                    severity="high",
                    dedupe_key=(
                        f"{self.code}:{user_id}:gate:{what}:{now.astimezone(LAGOS):%Y%m%d}"
                    ),
                    context={
                        **context,
                        "rail": rail,
                        "amount": naira(amount),
                        "held_before_send": True,
                    },
                ),
                False,
                now=now,
            )
        except Exception as exc:  # noqa: BLE001 - the hold stands without the alert
            log.error("aml_gate_alert_failed rule=%s err=%s", self.code, type(exc).__name__)
        return True


def hold_rules() -> list[AmlHoldRule]:
    return [AmlHoldRule(code) for code, rule in sorted(REGISTRY.items()) if rule.can_hold]
