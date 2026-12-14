"""The monitoring engine (AML plan 4.3): ``aml.run_rules`` every 5 minutes.

Mode (setting ``aml_engine_mode``, changed through the approval flow):

* ``off`` (default): nothing runs and nothing is held.
* ``shadow``: rules run and raise alerts marked ``shadow``; nothing is held.
* ``live``: real alerts, and the gate's hold rules apply (``gate_rules``).

A run looks at what is new since the stored cursor (with an overlap, because a
row can commit after a later one) and writes everything in one commit. A rule
that fails is skipped with an ops alert (once a day) and the cursor stays where
it was, so its window is looked at again; once rules have been failing for
``MAX_LOOKBACK`` the cursor moves on regardless.
Reruns are safe: the dedupe key and the cooldown stop a second alert.

The engine never moves or blocks money. It only writes alerts.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.aml_alert import ALERT_OPEN_STATUSES, AmlAlert
from app.db.models.aml_rule import AmlRule
from app.db.models.app_setting import AppSetting
from app.db.models.transaction import Transaction
from app.services.aml.alert_service import AlertCandidate, AlertService
from app.services.aml.rules import REGISTRY
from app.services.aml.rules.base import LAGOS, Window, aware

MODE_KEY = "aml_engine_mode"
CURSOR_KEY = "aml_engine_cursor"
OVERDUE_KEY = "aml_overdue_notified_on"
FAILING_KEY = "aml_engine_failing_since"
FAILED_NOTICE_KEY = "aml_rules_failed_notified"
MODES = ("off", "shadow", "live")

OVERLAP = timedelta(minutes=10)
FIRST_LOOKBACK = timedelta(hours=24)
MAX_LOOKBACK = timedelta(hours=48)

_HINT = "Open the AML alerts screen in the admin console."


def engine_mode(db: Session) -> str:
    """``off`` when the setting is missing or holds anything unexpected."""
    row = db.get(AppSetting, MODE_KEY)
    value = row.value if row is not None else "off"
    return value if value in MODES else "off"


@dataclass
class RunReport:
    mode: str
    users: int = 0
    raised: list[AmlAlert] = field(default_factory=list)
    failed_rules: list[str] = field(default_factory=list)
    skipped: bool = False  # another run holds the lock


def _ops_alert(kind: str, detail: str) -> None:
    try:
        from app.workers.tasks.aml_tasks import ops_alert  # noqa: PLC0415

        ops_alert(kind, detail, hint=_HINT)
    except Exception as exc:  # noqa: BLE001 - an email never fails a run
        log.warning("aml ops alert not sent kind=%s err=%s", kind, type(exc).__name__)


def _put(db: Session, key: str, value: str) -> None:
    row = db.get(AppSetting, key)
    if row is None:
        db.add(AppSetting(key=key, value=value))
    else:
        row.value = value


def read_cursor(db: Session) -> datetime | None:
    row = db.get(AppSetting, CURSOR_KEY)
    if row is None:
        return None
    try:
        return aware(datetime.fromisoformat(row.value))
    except ValueError:
        return None


def raise_once(
    db: Session, candidate: AlertCandidate, *, shadow: bool, now: datetime
) -> AmlAlert | None:
    """Raise unless this finding is already known. None when it was. Shadow and
    live findings are kept apart, so a shadow run never hides a real alert."""
    subject, day = candidate.dedupe_key.rsplit(":", 1)
    mode = "shadow" if shadow else "live"
    key = f"{subject}:{mode}:{day}"
    seen = db.query(AmlAlert.id).filter(AmlAlert.dedupe_key == key).first()
    if seen is None and candidate.cooldown is not None:
        seen = (
            db.query(AmlAlert.id)
            .filter(
                AmlAlert.rule_code == candidate.rule_code,  # indexed with created_at
                AmlAlert.dedupe_key.like(f"{subject}:{mode}:%"),
                AmlAlert.created_at > now - candidate.cooldown,
            )
            .first()
        )
    if seen is not None:
        return None
    return AlertService.raise_alert(db, replace(candidate, dedupe_key=key), shadow, now=now)


class Engine:
    @staticmethod
    def run(db: Session, *, now: datetime | None = None) -> RunReport:
        now = now or datetime.now(UTC)
        mode = engine_mode(db)
        if mode == "off":
            # Forget the cursor, so switching on again is not read as a gap.
            db.query(AppSetting).filter(AppSetting.key.in_([CURSOR_KEY, FAILING_KEY])).delete()
            db.commit()
            return RunReport(mode)
        if (
            db.get_bind().dialect.name == "postgresql"
            and not db.execute(
                text("SELECT pg_try_advisory_xact_lock(hashtext('aml.run_rules'))")
            ).scalar()
        ):
            db.rollback()
            return RunReport(mode, skipped=True)

        report = RunReport(mode)
        previous = read_cursor(db)
        since = previous - OVERLAP if previous else now - FIRST_LOOKBACK
        since = max(since, now - MAX_LOOKBACK)
        users = {
            uid
            for (uid,) in db.query(Transaction.user_id)
            .filter(Transaction.created_at >= since, Transaction.created_at <= now)
            .distinct()
            .all()
        }
        report.users = len(users)
        cache: dict = {}
        rows = db.query(AmlRule).filter(AmlRule.enabled.is_(True)).order_by(AmlRule.code).all()
        for row in rows:
            rule = REGISTRY.get(row.code)
            if rule is None:
                continue
            raised: list[AmlAlert] = []
            try:
                window = Window(
                    db=db,
                    since=since,
                    now=now,
                    users=users,
                    params=rule.params_model.model_validate(row.params),
                    severity=row.severity,
                    rule_code=row.code,
                    previous_cursor=previous,
                    _cache=cache,
                )
                with db.begin_nested():
                    for candidate in rule.evaluate(db, window):
                        alert = raise_once(db, candidate, shadow=mode == "shadow", now=now)
                        if alert is not None:
                            raised.append(alert)
            except Exception as exc:  # noqa: BLE001 - one rule never stops the rest
                log.error("aml_rule_failed rule=%s err=%s", row.code, type(exc).__name__)
                report.failed_rules.append(row.code)
                continue
            report.raised.extend(raised)

        notices: list[tuple[str, str]] = []
        today = now.astimezone(LAGOS).date().isoformat()
        if not report.failed_rules:
            db.query(AppSetting).filter(AppSetting.key == FAILING_KEY).delete()
            _put(db, CURSOR_KEY, now.isoformat())
        else:
            failing = db.get(AppSetting, FAILING_KEY)
            if failing is None:
                _put(db, FAILING_KEY, now.isoformat())
            elif now - aware(datetime.fromisoformat(failing.value)) >= MAX_LOOKBACK:
                # Waiting longer recovers nothing and re-reads everything each run.
                _put(db, CURSOR_KEY, now.isoformat())
            names = ",".join(report.failed_rules)
            told_failed = db.get(AppSetting, FAILED_NOTICE_KEY)
            if told_failed is None or told_failed.value != f"{today} {names}":
                _put(db, FAILED_NOTICE_KEY, f"{today} {names}")
                notices.append(("aml_rules_failed", f"rules={names}"))
        high = sum(
            1
            for a in report.raised
            if not a.shadow and a.severity == "high" and a.rule_code != "R14"
        )
        if high:
            notices.append(("aml_high_alerts", f"count={high}"))
        # System health goes to the people who run the system, shadow or not.
        health = [a.context.get("check") for a in report.raised if a.rule_code == "R14"]
        if health:
            notices.append(("aml_health", f"checks={','.join(map(str, health))}"))
        overdue = (
            db.query(AmlAlert.id)
            .filter(
                AmlAlert.status.in_(ALERT_OPEN_STATUSES),
                AmlAlert.shadow.is_(False),
                AmlAlert.due_at < now,
            )
            .count()
        )
        told = db.get(AppSetting, OVERDUE_KEY)
        if overdue and (told is None or told.value != today):
            _put(db, OVERDUE_KEY, today)
            notices.append(("aml_alerts_overdue", f"count={overdue}"))
        db.commit()
        for kind, detail in notices:
            _ops_alert(kind, detail)
        return report
