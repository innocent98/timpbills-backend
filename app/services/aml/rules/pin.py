"""Account takeover signals, read from ``security_events``.

R08: repeated PIN lockouts or failed face checks.
R15: a protection turned off or loosened, or a new device, then a large amount
sent within a day.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta
from decimal import Decimal

from pydantic import Field
from sqlalchemy.orm import Session

from app.db.models.customer_security import SecurityEvent
from app.services.aml.alert_service import AlertCandidate
from app.services.aml.rules.base import (
    Rule,
    RuleParams,
    Window,
    aware,
    chunks,
    doubling_step,
    naira,
    refs,
)

PIN_LOCKED = "pin_locked"
FACE_FAILED = "step_up_failed"
NEW_DEVICE = "new_device"
PROTECTION_CHANGED = "protection_changed"


class LockoutParams(RuleParams):
    pin_lockouts: int = Field(default=3, ge=1, le=100)
    face_failures: int = Field(default=5, ge=1, le=100)
    window_days: int = Field(default=7, ge=1, le=90)


class Lockouts(Rule):
    code = "R08"
    name = "Repeated wrong PINs or failed face checks"
    description = "Repeated PIN lockouts or failed face checks, a sign someone else is trying."
    params_model = LockoutParams
    default_severity = "high"

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: LockoutParams = window.params
        span = timedelta(days=p.window_days)
        kinds = (PIN_LOCKED, FACE_FAILED)
        users = [
            uid
            for (uid,) in db.query(SecurityEvent.user_id)
            .filter(
                SecurityEvent.kind.in_(kinds),
                SecurityEvent.created_at >= window.since,
                SecurityEvent.created_at <= window.now,
            )
            .distinct()
            .all()
        ]
        for batch in chunks(users):
            rows = (
                db.query(SecurityEvent.user_id, SecurityEvent.kind, SecurityEvent.created_at)
                .filter(
                    SecurityEvent.user_id.in_(batch),
                    SecurityEvent.kind.in_(kinds),
                    SecurityEvent.created_at > window.now - span,
                    SecurityEvent.created_at <= window.now,
                )
                .order_by(SecurityEvent.created_at)
                .all()
            )
            by_user: dict = {}
            for uid, kind, at in rows:
                by_user.setdefault(uid, []).append((kind, aware(at)))
            for uid, items in by_user.items():
                pins = sum(1 for k, _ in items if k == PIN_LOCKED)
                faces = sum(1 for k, _ in items if k == FACE_FAILED)
                if pins >= p.pin_lockouts or faces >= p.face_failures:
                    yield window.candidate(
                        user_id=uid,
                        # Alert again if it gets much worse, not only once.
                        subject=(
                            f"{uid}:{doubling_step(pins, p.pin_lockouts)}"
                            f":{doubling_step(faces, p.face_failures)}"
                        ),
                        at=items[-1][1],
                        cooldown=span,
                        context={"pin_lockouts": pins, "failed_face_checks": faces},
                    )


def weakens(kind: str, detail: dict | None) -> str | None:
    """What made the account less protected, or None."""
    if kind == NEW_DEVICE:
        return NEW_DEVICE
    detail = detail or {}
    # ``pending`` holds only loosenings (they wait 12 hours); ``face_login``
    # off is applied at once.
    if detail.get("pending"):
        return "protection_loosened"
    if (detail.get("applied") or {}).get("face_login") is False:
        return "face_login_off"
    return None


class ProtectionOffParams(RuleParams):
    min_amount: Decimal = Field(default=Decimal("100000"), ge=1000, le=100_000_000)
    window_hours: int = Field(default=24, ge=1, le=168)


class ProtectionOff(Rule):
    code = "R15"
    name = "Protection turned off, then a large amount sent"
    description = (
        "A protection is turned off, or a new device appears, and a large amount "
        "is sent within a day."
    )
    params_model = ProtectionOffParams

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: ProtectionOffParams = window.params
        span = timedelta(hours=p.window_hours)
        by_user = window.events(span)
        senders = [
            uid
            for uid, events in by_user.items()
            if any(e.is_transfer and window.is_new(e) for e in events)
        ]
        for batch in chunks(senders):
            rows = (
                db.query(SecurityEvent)
                .filter(
                    SecurityEvent.user_id.in_(batch),
                    SecurityEvent.kind.in_((PROTECTION_CHANGED, NEW_DEVICE)),
                    SecurityEvent.created_at >= window.since - span,
                    SecurityEvent.created_at <= window.now,
                )
                .order_by(SecurityEvent.created_at)
                .all()
            )
            signals: dict = {}
            for row in rows:
                why = weakens(row.kind, row.detail)
                if why:
                    signals.setdefault(row.user_id, []).append((why, aware(row.created_at)))
            for uid, items in signals.items():
                transfers = [e for e in by_user[uid] if e.is_transfer]
                for e in (e for e in transfers if window.is_new(e)):
                    before = [(why, at) for why, at in items if e.at - span <= at <= e.at]
                    if not before:
                        continue
                    since = before[0][1]
                    group = [x for x in transfers if since <= x.at <= e.at]
                    total = sum((x.amount for x in group), Decimal(0))
                    if total >= p.min_amount:
                        yield window.candidate(
                            user_id=uid,
                            subject=str(uid),
                            at=e.at,
                            cooldown=span,
                            context={
                                "signals": sorted({why for why, _ in before}),
                                "money_out": naira(total),
                                "references": refs(group),
                            },
                        )
                        break
