"""Monthly AML management information (AML plan 4.5, Task 11).

For the compliance officer and for Anchor (Baseline 5.8(a)(ii), 5.9(a)(v)):
alerts by rule and outcome (also the yearly threshold tuning document,
Baseline 5.5(b)), screening results, case ageing and SLA breaches, holds,
restrictions, approvals including every break-glass use, and an admin
access review. Counts only, plus the break-glass and admin lists; no
customer PII. Reading it is an audited action.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminUser
from app.db.models.aml_alert import AmlAlert
from app.db.models.aml_case import AmlCase
from app.db.models.screening_result import ScreeningResult
from app.db.models.transaction_hold import TransactionHold
from app.db.models.user_access_event import UserAccessEvent
from app.services.admin_audit_service import AdminAuditService
from app.services.aml.str_export import ReportError

_MONTH = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
_AGE_BUCKETS = ((7, "0_7_days"), (30, "8_30_days"), (None, "over_30_days"))


def month_bounds(month: str) -> tuple[datetime, datetime]:
    m = _MONTH.match(month or "")
    if not m:
        raise ReportError("INVALID_MONTH", 400, "Use a month like 2026-12.", {"field": "month"})
    year, mon = int(m.group(1)), int(m.group(2))
    start = datetime(year, mon, 1, tzinfo=UTC)
    end = datetime(year + (mon == 12), 1 if mon == 12 else mon + 1, 1, tzinfo=UTC)
    return start, end


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _nested(counter: Counter) -> dict:
    out: dict[str, dict[str, int]] = {}
    for (outer, inner), n in sorted(counter.items()):
        out.setdefault(str(outer), {})[str(inner)] = n
    return out


def _value(v) -> str:
    return str(getattr(v, "value", v))


def summary(db: Session, *, actor: AdminUser, month: str, request: Any = None) -> dict:
    start, end = month_bounds(month)
    now = datetime.now(UTC)
    as_of = min(end, now)

    def in_month(col):
        return (col >= start) & (col < end)

    alerts = db.query(AmlAlert).filter(in_month(AmlAlert.created_at)).all()
    screening = db.query(ScreeningResult).filter(in_month(ScreeningResult.checked_at)).all()
    holds = db.query(TransactionHold).filter(in_month(TransactionHold.created_at)).all()
    access = db.query(UserAccessEvent).filter(in_month(UserAccessEvent.created_at)).all()
    approvals = db.query(AdminApproval).filter(in_month(AdminApproval.requested_at)).all()
    opened = db.query(AmlCase).filter(in_month(AmlCase.created_at)).all()
    closed = db.query(AmlCase).filter(in_month(AmlCase.closed_at)).all()
    # Cases open at the end of the month (or now, for the current month).
    open_cases = (
        db.query(AmlCase)
        .filter(AmlCase.created_at < as_of)
        .filter((AmlCase.closed_at.is_(None)) | (AmlCase.closed_at >= as_of))
        .all()
    )

    ageing = dict.fromkeys((b for _, b in _AGE_BUCKETS), 0)
    for c in open_cases:
        days = (as_of - _aware(c.created_at)).days
        for limit, bucket in _AGE_BUCKETS:
            if limit is None or days <= limit:
                ageing[bucket] += 1
                break

    def breached(due, done) -> bool:
        due, done = _aware(due), _aware(done)
        return due is not None and (done or as_of) > due

    alert_breaches = sum(
        1
        for a in alerts
        if breached(a.due_at, a.closed_at if a.status not in ("new", "in_review") else None)
    )
    case_breaches = sum(
        1 for c in {*opened, *closed, *open_cases} if breached(c.sla_due_at, c.closed_at)
    )

    admins = {a.id: a for a in db.query(AdminUser).all()}
    break_glass = [
        {
            "approval_id": str(a.id),
            "action_type": a.action_type,
            "requested_by": admins[a.requested_by].email if a.requested_by in admins else None,
            "decided_at": _aware(a.decided_at).isoformat() if a.decided_at else None,
            "reason": a.reason,
            "decision_reason": a.decision_reason,
        }
        for a in approvals
        if a.self_approved
    ]
    report = {
        "month": month,
        "period": {"from": start.isoformat(), "to": end.isoformat(), "as_of": as_of.isoformat()},
        "alerts": {
            "total": len(alerts),
            "by_rule_and_status": _nested(Counter((a.rule_code, a.status) for a in alerts)),
            "shadow": sum(1 for a in alerts if a.shadow),
            "sla_breaches": alert_breaches,
        },
        "screening": {
            "total": len(screening),
            "by_outcome": dict(Counter(s.outcome for s in screening)),
            "matches_by_resolution": dict(
                Counter(s.resolution or "none" for s in screening if s.outcome == "match")
            ),
        },
        "cases": {
            "opened": len(opened),
            "closed": len(closed),
            "closed_by_decision": dict(Counter(c.decision for c in closed)),
            "open_at_period_end": len(open_cases),
            "ageing": ageing,
            "sla_breaches": case_breaches,
            "str_filed": db.query(AmlCase).filter(in_month(AmlCase.str_filed_at)).count(),
        },
        "holds": {
            "total": len(holds),
            "by_source_and_status": _nested(Counter((h.source, h.status) for h in holds)),
        },
        "restrictions": {
            "total": len(access),
            "by_state_and_reason": _nested(
                Counter((_value(e.to_state), e.reason_code) for e in access)
            ),
        },
        "approvals": {
            "total": len(approvals),
            "by_action_and_status": _nested(Counter((a.action_type, a.status) for a in approvals)),
            "break_glass_uses": break_glass,
        },
        "admin_access_review": [
            {
                "email": a.email,
                "role": _value(a.role),
                "is_active": bool(a.is_active),
                "last_login_at": _aware(a.last_login_at).isoformat() if a.last_login_at else None,
            }
            for a in sorted(admins.values(), key=lambda x: (_value(x.role), x.email))
        ],
    }
    AdminAuditService.record(
        db,
        actor=actor,
        action="aml.summary_view",
        target_type="aml_report",
        target_id=f"summary:{month}",
        request=request,
    )
    return report
