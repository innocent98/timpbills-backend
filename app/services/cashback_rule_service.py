# mypy: disable-error-code="arg-type,assignment"
# (legacy untyped Column models: every attribute reads as Column[...] without a plugin)
"""Admin changes to ``cashback_rules`` (rates, minimum, caps, on/off).

Money rules, so a change is a request a second admin approves
(``cashback.rule.update``). The request carries only the fields that change, so
two pending requests cannot silently undo each other. Caps belong to a cap
group (airtime and data share one), so a cap change writes every rule of the
group. ``mode`` and ``max_commission_share`` (never pay more than half of what
the provider pays us) are not editable here.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy.orm import Session

from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminUser
from app.db.models.earning import CashbackMode, CashbackRule
from app.services.admin_audit_service import AdminAuditService
from app.services.cashback_service import _SERVICE_BY_TYPE, tightest_caps

ACTION = "cashback.rule.update"
CAP_FIELDS = ("daily_cap", "monthly_cap")
EDITABLE_FIELDS = ("enabled", "rate", "min_amount", *CAP_FIELDS)
# Services the engine really pays cashback on. A rule outside this set must stay
# off, or the app would advertise money nobody gets.
PAYABLE = frozenset(_SERVICE_BY_TYPE.values())
LABELS = {
    "airtime": "Airtime",
    "data": "Data",
    "electricity": "Electricity",
    "cable": "Cable TV",
    "card": "Card payments",
}
_BOUNDS: dict[str, tuple[Decimal, Decimal]] = {
    "percent_rate": (Decimal("0"), Decimal("10")),
    "flat_rate": (Decimal("0"), Decimal("1000")),
    "min_amount": (Decimal("0"), Decimal("1000000")),
    "daily_cap": (Decimal("1"), Decimal("100000")),
    "monthly_cap": (Decimal("1"), Decimal("1000000")),
}


class CashbackRuleError(Exception):
    def __init__(self, code: str, status: int, message: str, details: dict | None = None) -> None:
        super().__init__(code)
        self.code, self.status, self.message, self.details = code, status, message, details


def _bad(message: str, field: str) -> CashbackRuleError:
    return CashbackRuleError("CASHBACK_RULE_INVALID", 422, message, {"field": field})


def _number(value: Any, field: str, bounds_key: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float | str | Decimal):
        raise _bad("Must be a number.", field)
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        raise _bad("Must be a number.", field) from None
    if not number.is_finite():
        raise _bad("Must be a number.", field)
    if number != number.quantize(Decimal("0.01")):
        raise _bad("At most two decimal places.", field)
    low, high = _BOUNDS[bounds_key]
    if not low <= number <= high:
        raise _bad(f"Must be between {low:f} and {high:f}.", field)
    return number.quantize(Decimal("0.01"))


def get_rule(db: Session, service_key: str) -> CashbackRule:
    rule = db.get(CashbackRule, service_key)
    if rule is None:
        raise CashbackRuleError("CASHBACK_RULE_UNKNOWN", 404, "That cashback line does not exist.")
    return rule


def group_rules(db: Session, cap_group: str) -> list[CashbackRule]:
    return (
        db.query(CashbackRule)
        .filter(CashbackRule.cap_group == cap_group)
        .order_by(CashbackRule.service_key)
        .all()
    )


def _text(value: Decimal | None) -> str | None:
    return None if value is None else f"{Decimal(value):.2f}"


def current(db: Session, rule: CashbackRule) -> dict[str, Any]:
    """The values in force; caps are the tightest across the cap group, which is
    what the engine applies."""
    daily, monthly = tightest_caps(group_rules(db, rule.cap_group))
    return {
        "enabled": bool(rule.enabled),
        "rate": _text(rule.rate),
        "min_amount": _text(rule.min_amount),
        "daily_cap": _text(daily),
        "monthly_cap": _text(monthly),
    }


def _clean(rule: CashbackRule, field: str, value: Any) -> Any:
    if field == "enabled":
        if not isinstance(value, bool):
            raise _bad("Must be true or false.", field)
        return value
    if field in CAP_FIELDS:
        return None if value is None else _text(_number(value, field, field))
    if field == "rate":
        kind = "flat_rate" if rule.mode == CashbackMode.flat.value else "percent_rate"
        return _text(_number(value, field, kind))
    return _text(_number(value, field, field))


def validate(db: Session, payload: dict) -> dict:
    """``{"service_key", "mode", "changes"}`` canonical, with only the fields that
    differ from today. Checks the state the change would leave behind. ``mode`` is
    always taken from the rule, so the approver reads the rate in the right unit."""
    if set(payload) - {"mode"} != {"service_key", "changes"} or not isinstance(
        payload.get("changes"), dict
    ):
        raise CashbackRuleError(
            "APPROVAL_PAYLOAD_INVALID", 422, "Payload must have exactly: changes, service_key."
        )
    rule = get_rule(db, str(payload["service_key"]))
    unknown = set(payload["changes"]) - set(EDITABLE_FIELDS)
    if unknown:
        raise _bad(f"Cannot be changed: {', '.join(sorted(unknown))}.", sorted(unknown)[0])
    before = current(db, rule)
    changes = {
        field: cleaned
        for field, value in payload["changes"].items()
        if (cleaned := _clean(rule, field, value)) != before[field]
    }
    if not changes:
        raise CashbackRuleError("SETTING_UNCHANGED", 409, "That is already the current value.")
    after = {**before, **changes}
    if after["enabled"]:
        if rule.service_key not in PAYABLE:
            raise _bad("Cashback for this service is not built yet, so it stays off.", "enabled")
        if Decimal(after["rate"]) <= 0:
            raise _bad("Set a rate above 0, or switch the line off.", "rate")
    if (
        after["daily_cap"] is not None
        and after["monthly_cap"] is not None
        and Decimal(after["daily_cap"]) > Decimal(after["monthly_cap"])
    ):
        raise _bad("The daily cap cannot be above the monthly cap.", "daily_cap")
    return {"service_key": rule.service_key, "mode": rule.mode, "changes": changes}


def apply_change(
    db: Session,
    *,
    actor: AdminUser,
    payload: dict,
    reason: str,
    approval_id: Any = None,
    request: Any = None,
) -> None:
    """Re-validate against today's values and write. Flushes, does not commit."""
    clean = validate(db, payload)
    rule = get_rule(db, clean["service_key"])
    changes = clean["changes"]
    before = current(db, rule)
    if "enabled" in changes:
        rule.enabled = changes["enabled"]
    for field in ("rate", "min_amount"):
        if field in changes:
            setattr(rule, field, Decimal(changes[field]))
    for field in CAP_FIELDS:
        if field not in changes:
            continue
        value = None if changes[field] is None else Decimal(changes[field])
        for member in group_rules(db, rule.cap_group):
            setattr(member, field, value)
    db.flush()
    AdminAuditService.record(
        db,
        actor=actor,
        action="cashback.rule.change",
        target_type="cashback_rule",
        target_id=rule.service_key,
        before={k: before[k] for k in changes},
        after=dict(changes),
        reason=reason,
        approval_id=approval_id,
        request=request,
    )


def describe_all(db: Session) -> list[dict[str, Any]]:
    pending = {
        a.payload.get("service_key"): str(a.id)
        for a in db.query(AdminApproval)
        .filter(AdminApproval.action_type == ACTION, AdminApproval.status == "pending")
        .all()
    }
    order = list(LABELS)
    rules = sorted(
        db.query(CashbackRule).all(),
        key=lambda r: order.index(r.service_key) if r.service_key in order else len(order),
    )
    out = []
    for rule in rules:
        out.append(
            {
                "service_key": rule.service_key,
                "label": LABELS.get(rule.service_key, rule.service_key.title()),
                "mode": rule.mode,
                **current(db, rule),
                "max_commission_share": f"{Decimal(rule.max_commission_share):.2f}",
                "cap_group": rule.cap_group,
                "shares_caps_with": [
                    LABELS.get(r.service_key, r.service_key.title())
                    for r in group_rules(db, rule.cap_group)
                    if r.service_key != rule.service_key
                ],
                "can_enable": rule.service_key in PAYABLE,
                "pending_approval_id": pending.get(rule.service_key),
            }
        )
    return out
