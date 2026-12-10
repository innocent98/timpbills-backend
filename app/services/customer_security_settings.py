"""Night Shield and Large amount check (N18): the customer's own protections,
and the step-up policy the transaction gate asks before money leaves.

* **Night Shield**: inside the Lagos night window ``[night_start, night_end)``
  (wrapping midnight), a payment at or above ``night_amount`` needs a face
  check.
* **Large amount check**: any hour, a payment at or above ``large_amount``
  needs one.

**Cool-off (Adebayo, 2026-12-09):** a change that weakens a protection (turn
it off, raise its amount, narrow the night window) takes effect 12 hours after
it was asked for and needs the PIN token; a change that strengthens one takes
effect at once and needs no PIN. A strengthening (or an equal) value for a
field cancels that field's pending weakening. Changes to a protection that is
off are instant: nothing is weakened. Every change writes a
``security_events`` row, and a scheduled weakening notifies the customer, so
the real owner can turn it back on within the 12 hours.

No row means the defaults (both off). Rows are created on the first change.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.customer_security import SecurityEvent, UserSecuritySettings
from app.db.models.user import User
from app.services.transaction_gate import StepUpNeed

LAGOS = ZoneInfo("Africa/Lagos")
COOL_OFF = timedelta(hours=12)
METHOD = "dojah_liveness"
MIN_AMOUNT = Decimal("1.00")
MAX_AMOUNT = Decimal("100000000.00")

FIELDS = (
    "night_shield_enabled",
    "night_start",
    "night_end",
    "night_amount",
    "large_amount_enabled",
    "large_amount",
)


class WeakeningNeedsPin(Exception):
    """Turning a protection off or loosening it needs the PIN token."""


class InvalidSecuritySettings(ValueError):
    pass


class ProtectionNeedsBvn(Exception):
    """A protection needs a verified BVN: its face check matches the BVN photo.
    Turning one on without it would block the user's own payments."""


@dataclass(frozen=True)
class Values:
    night_shield_enabled: bool = False
    night_start: time = time(22, 0)
    night_end: time = time(6, 0)
    night_amount: Decimal = Decimal("50000.00")
    large_amount_enabled: bool = False
    large_amount: Decimal = Decimal("100000.00")


DEFAULTS = Values()


# ── value helpers ──────────────────────────────────────────────────────────


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None or dt.tzinfo is not None:
        return dt
    return dt.replace(tzinfo=UTC)


def _hhmm(t: time) -> str:
    return t.strftime("%H:%M")


def _money(v: Decimal) -> str:
    return str(Decimal(v).quantize(Decimal("0.01")))


def _to_json(field: str, value) -> object:
    if field in ("night_start", "night_end"):
        return _hhmm(value)
    if field in ("night_amount", "large_amount"):
        return _money(value)
    return bool(value)


def _from_json(field: str, value) -> object:
    if field in ("night_start", "night_end"):
        hh, mm = str(value).split(":")[:2]
        return time(int(hh), int(mm))
    if field in ("night_amount", "large_amount"):
        return Decimal(str(value)).quantize(Decimal("0.01"))
    return bool(value)


def _minutes(start: time, end: time) -> set[int]:
    s, e = start.hour * 60 + start.minute, end.hour * 60 + end.minute
    if s == e:
        return set()
    if s < e:
        return set(range(s, e))
    return set(range(s, 1440)) | set(range(0, e))


def in_window(start: time, end: time, at: datetime) -> bool:
    local = at.astimezone(LAGOS)
    m = local.hour * 60 + local.minute
    s, e = start.hour * 60 + start.minute, end.hour * 60 + end.minute
    if s == e:
        return False
    if s < e:
        return s <= m < e
    return m >= s or m < e


def _row_values(row: UserSecuritySettings | None) -> Values:
    if row is None:
        return DEFAULTS
    return Values(
        night_shield_enabled=bool(row.night_shield_enabled),
        night_start=row.night_start,
        night_end=row.night_end,
        night_amount=Decimal(row.night_amount).quantize(Decimal("0.01")),
        large_amount_enabled=bool(row.large_amount_enabled),
        large_amount=Decimal(row.large_amount).quantize(Decimal("0.01")),
    )


def _pending(row: UserSecuritySettings | None) -> dict:
    if row is None or not row.pending_change:
        return {}
    return {f: _from_json(f, v) for f, v in row.pending_change.items() if f in FIELDS}


def effective_values(row: UserSecuritySettings | None, now: datetime) -> Values:
    """What is in force at ``now``: the stored values, plus the pending change
    once its 12 hours have passed. Pure: the row is not touched."""
    current = _row_values(row)
    due = row is not None and row.pending_effective_at is not None
    if due and _aware(row.pending_effective_at) <= now:
        return replace(current, **_pending(row))
    return current


# ── the policy the transaction gate asks ────────────────────────────────────


class CustomerStepUpPolicy:
    """Registered with the gate by default (``transaction_gate._builtin_policies``).
    Fails closed: if the settings cannot be read the payment is refused (503)."""

    fail_closed = True

    def required(
        self, db: Session, user_id: UUID, rail: str, amount: Decimal, now: datetime
    ) -> StepUpNeed | list[str]:
        row = db.get(UserSecuritySettings, user_id)
        if row is None:
            return []
        v = effective_values(row, now)
        amount = Decimal(amount)
        if (
            v.night_shield_enabled
            and amount >= v.night_amount
            and in_window(v.night_start, v.night_end, now)
        ):
            return StepUpNeed([METHOD], "night_shield")
        if v.large_amount_enabled and amount >= v.large_amount:
            return StepUpNeed([METHOD], "large_amount")
        return []


# ── the settings service ───────────────────────────────────────────────────


class SecuritySettingsService:
    def __init__(self, db: Session, *, now: datetime | None = None) -> None:
        self._db = db
        self._now = now or datetime.now(UTC)

    def view(self, user_id: UUID) -> dict:
        row = self._db.get(UserSecuritySettings, user_id)
        if self._apply_due(row):
            self._db.commit()
        return self._view(row)

    def update(self, user_id: UUID, changes: dict, *, pin_ok: bool) -> dict:
        changes = {k: v for k, v in changes.items() if v is not None}
        self._validate(changes)
        row = self._db.get(UserSecuritySettings, user_id)
        self._apply_due(row)
        current = _row_values(row)
        pending = _pending(row)

        target = replace(current, **changes)
        if target.night_start == target.night_end:
            raise InvalidSecuritySettings("night_start and night_end must differ")
        turning_on = (target.night_shield_enabled and not current.night_shield_enabled) or (
            target.large_amount_enabled and not current.large_amount_enabled
        )
        if turning_on:
            user = self._db.get(User, user_id)
            if user is None or not user.bvn_bidx:
                raise ProtectionNeedsBvn()

        weak = self._weakening(current, target)
        if weak and not pin_ok:
            raise WeakeningNeedsPin()

        now_values = {f: getattr(target, f) for f in changes if f not in weak}
        # A field the request touches and does not weaken drops its pending value.
        for f in changes:
            if f not in weak:
                pending.pop(f, None)
        pending.update({f: getattr(target, f) for f in weak})
        # Once everything pending lands, the window must still be a window.
        landed = replace(replace(current, **now_values), **pending)
        if landed.night_start == landed.night_end:
            raise InvalidSecuritySettings("night_start and night_end must differ")

        if row is None:
            row = UserSecuritySettings(user_id=user_id, created_at=self._now)
            for f in FIELDS:
                setattr(row, f, getattr(DEFAULTS, f))
            self._db.add(row)
        for f, value in now_values.items():
            setattr(row, f, value)
        if weak:
            row.pending_effective_at = self._now + COOL_OFF
        row.pending_change = {f: _to_json(f, v) for f, v in pending.items()} or None
        if not pending:
            row.pending_effective_at = None
        row.updated_at = self._now

        self._db.add(
            SecurityEvent(
                user_id=user_id,
                kind="protection_changed",
                detail={
                    "applied": {f: _to_json(f, v) for f, v in now_values.items()},
                    "pending": {f: _to_json(f, getattr(target, f)) for f in weak},
                    "effective_at": row.pending_effective_at.isoformat() if weak else None,
                },
                created_at=self._now,
            )
        )
        self._db.commit()
        if weak:
            _notify(self._db, user_id, "protection_weakening_scheduled")
        log.info("security_settings_changed weak=%s applied=%s", sorted(weak), sorted(now_values))
        return self._view(row)

    # ── internals ─────────────────────────────────────────────────────────

    def _apply_due(self, row: UserSecuritySettings | None) -> bool:
        """Write a pending change whose 12 hours have passed into the row."""
        if row is None or row.pending_effective_at is None:
            return False
        if _aware(row.pending_effective_at) > self._now:
            return False
        for f, v in _pending(row).items():
            setattr(row, f, v)
        row.pending_change = None
        row.pending_effective_at = None
        return True

    @staticmethod
    def _weakening(current: Values, target: Values) -> set[str]:
        weak: set[str] = set()
        night_on = current.night_shield_enabled
        large_on = current.large_amount_enabled
        if night_on and not target.night_shield_enabled:
            weak.add("night_shield_enabled")
        if large_on and not target.large_amount_enabled:
            weak.add("large_amount_enabled")
        if night_on and target.night_amount > current.night_amount:
            weak.add("night_amount")
        if large_on and target.large_amount > current.large_amount:
            weak.add("large_amount")
        if night_on and not _minutes(current.night_start, current.night_end) <= _minutes(
            target.night_start, target.night_end
        ):
            # The new window misses part of the old one: both ends wait together.
            weak.update({"night_start", "night_end"})
        # Only changed fields can differ from ``current``, so ``weak`` holds
        # changed fields plus, for the window, its other end.
        return weak

    @staticmethod
    def _validate(changes: dict) -> None:
        unknown = set(changes) - set(FIELDS)
        if unknown:
            raise InvalidSecuritySettings(f"unknown fields: {sorted(unknown)}")
        if not changes:
            raise InvalidSecuritySettings("nothing to change")
        for f in ("night_amount", "large_amount"):
            if f in changes:
                try:
                    v = Decimal(changes[f])
                except (InvalidOperation, TypeError, ValueError):
                    raise InvalidSecuritySettings(f"{f} is not an amount") from None
                if not (MIN_AMOUNT <= v <= MAX_AMOUNT):
                    raise InvalidSecuritySettings(f"{f} is out of range")
                changes[f] = v.quantize(Decimal("0.01"))

    def _view(self, row: UserSecuritySettings | None) -> dict:
        v = _row_values(row)
        pending = _pending(row)
        body = {f: _to_json(f, getattr(v, f)) for f in FIELDS}
        body["timezone"] = "Africa/Lagos"
        body["pending_change"] = (
            {
                **{f: _to_json(f, val) for f, val in pending.items()},
                "effective_at": _aware(row.pending_effective_at).isoformat(),
            }
            if pending
            else None
        )
        body["updated_at"] = _aware(row.updated_at).isoformat() if row is not None else None
        return body


def _notify(db: Session, user_id: UUID, event_name: str) -> None:
    from app.services.wallet_hold_service import notify_user  # noqa: PLC0415

    notify_user(db, user_id, event_name)
