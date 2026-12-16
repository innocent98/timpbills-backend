"""Read and change rule thresholds (AML plan 4.3, N8: a change needs a second
admin). ``version`` on the row stops an approval asked against an older version
from overwriting a newer one."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.db.models.admin_user import AdminUser
from app.db.models.aml_alert import ALERT_SEVERITIES
from app.db.models.aml_rule import RULE_ACTIONS, AmlRule
from app.services.admin_audit_service import AdminAuditService
from app.services.aml.rules import REGISTRY

EDITABLE = ("enabled", "severity", "action", "params")
_PAYLOAD_KEYS = {"code", "version", *EDITABLE}


class RuleError(Exception):
    def __init__(self, code: str, status: int, message: str, details: dict | None = None) -> None:
        super().__init__(code)
        self.code, self.status, self.message, self.details = code, status, message, details


def rule_dict(row: AmlRule) -> dict:
    rule = REGISTRY.get(row.code)
    return {
        "code": row.code,
        "name": row.name,
        "description": row.description,
        "enabled": bool(row.enabled),
        "severity": row.severity,
        "action": row.action,
        "can_hold": bool(rule and rule.can_hold),
        "params": dict(row.params),
        "version": row.version,
        "updated_by": str(row.updated_by) if row.updated_by else None,
        "updated_at": row.updated_at.replace(tzinfo=row.updated_at.tzinfo or UTC).isoformat(),
    }


def _get(db: Session, code: Any, *, lock: bool = False) -> AmlRule:
    q = db.query(AmlRule).filter(AmlRule.code == str(code))
    if lock:
        q = q.with_for_update().populate_existing()
    row = q.first()
    if row is None or row.code not in REGISTRY:
        raise RuleError("RULE_NOT_FOUND", 404, "That rule does not exist.")
    return row


def _params(code: str, raw: Any) -> dict:
    try:
        return REGISTRY[code].params_model.model_validate(raw).model_dump(mode="json")
    except ValidationError as exc:
        fields = sorted({".".join(str(p) for p in e["loc"]) or "params" for e in exc.errors()})
        raise RuleError(
            "RULE_INVALID", 422, "Those rule settings are not valid.", {"fields": fields}
        ) from None


def _state(row: AmlRule) -> dict:
    """What is stored now, not re-validated: a row the current model rejects
    must still be editable, or it could never be repaired."""
    return {
        "enabled": bool(row.enabled),
        "severity": row.severity,
        "action": row.action,
        "params": dict(row.params),
    }


def _known_params(row: AmlRule) -> dict:
    """Stored thresholds the rule still has, with defaults for any it gained."""
    rule = REGISTRY[row.code]
    fields = rule.params_model.model_fields
    return {**rule.defaults(), **{k: v for k, v in row.params.items() if k in fields}}


def validate_payload(db: Session, payload: dict, *, lock: bool = False) -> tuple[AmlRule, dict]:
    """The full new state of one rule, checked. Returns (row, clean payload)."""
    if set(payload) != _PAYLOAD_KEYS:
        raise RuleError("RULE_INVALID", 422, "Those rule settings are not valid.")
    row = _get(db, payload["code"], lock=lock)
    if payload["version"] != row.version:
        raise RuleError(
            "RULE_CHANGED",
            409,
            "This rule changed since you asked. Ask again.",
            {"version": row.version},
        )
    if not isinstance(payload["enabled"], bool):
        raise RuleError(
            "RULE_INVALID", 422, "Those rule settings are not valid.", {"fields": ["enabled"]}
        )
    if payload["severity"] not in ALERT_SEVERITIES:
        raise RuleError(
            "RULE_INVALID", 422, "Those rule settings are not valid.", {"fields": ["severity"]}
        )
    if payload["action"] not in RULE_ACTIONS:
        raise RuleError(
            "RULE_INVALID", 422, "Those rule settings are not valid.", {"fields": ["action"]}
        )
    if payload["action"] == "hold" and not REGISTRY[row.code].can_hold:
        raise RuleError(
            "RULE_ACTION_NOT_SUPPORTED",
            422,
            "This rule can only raise alerts. It cannot pause payments.",
        )
    clean = {
        "code": row.code,
        "version": row.version,
        "enabled": payload["enabled"],
        "severity": payload["severity"],
        "action": payload["action"],
        "params": _params(row.code, payload["params"]),
    }
    if {k: clean[k] for k in EDITABLE} == _state(row):
        raise RuleError("RULE_UNCHANGED", 409, "Those are already the current values.")
    return row, clean


def build_change(db: Session, code: str, changes: dict) -> dict:
    """The approval payload for a partial edit: unnamed fields and unnamed
    thresholds keep their current values."""
    row = _get(db, code)
    payload = {"code": row.code, "version": row.version, **_state(row)}
    payload["params"] = _known_params(row)
    for key in ("enabled", "severity", "action"):
        if changes.get(key) is not None:
            payload[key] = changes[key]
    if changes.get("params"):
        payload["params"] = {**payload["params"], **changes["params"]}
    return validate_payload(db, payload)[1]


def apply_change(
    db: Session,
    *,
    actor: AdminUser,
    payload: dict,
    reason: str | None,
    approval_id: Any = None,
    request: Any = None,
) -> None:
    """Write the new state and its audit row. Flushes; the caller commits."""
    row, clean = validate_payload(db, payload, lock=True)
    before = _state(row)
    row.enabled = clean["enabled"]
    row.severity = clean["severity"]
    row.action = clean["action"]
    row.params = clean["params"]
    row.version += 1
    row.updated_by = actor.id
    row.updated_at = datetime.now(UTC)
    AdminAuditService.record(
        db,
        actor=actor,
        action="aml.rule.update",
        target_type="aml_rule",
        target_id=row.code,
        before=before,
        after=_state(row),
        reason=reason,
        approval_id=approval_id,
        request=request,
    )
