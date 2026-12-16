"""Write path for runtime settings (AML plan Task 4).

``app_settings`` stays the dumb key/value table; this service is the only
admin-facing way to change it. Every key must be registered in
``EDITABLE_SETTINGS`` with a type, bounds and who may ask for a change. A value
is validated when it is WRITTEN (and again when an approval executes), so a bad
value can never reach the readers (outbound limits, the refund threshold, the
break-glass switch). A key that ``needs_approval`` becomes a request that a
second person approves; the readers keep the old value until then.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy.orm import Session

from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminUser
from app.db.models.app_setting import AppSetting
from app.services import reward_settings as rewards
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_permissions import has_permission


class SettingError(Exception):
    def __init__(self, code: str, status: int, message: str, details: dict | None = None) -> None:
        super().__init__(code)
        self.code, self.status, self.message, self.details = code, status, message, details


@dataclass(frozen=True)
class SettingSpec:
    type: str  # "decimal" | "int" | "bool" | "enum" | "milestones"
    default: str
    description: str
    min: Decimal | None = None
    max: Decimal | None = None
    choices: tuple[str, ...] = ()
    needs_approval: bool = True
    # Who may ask for a change, and who may approve it (when needs_approval).
    request_permission: str = "settings.limits.request"
    approve_permission: str = "settings.limits.approve"
    # Keys that must stay ordered: (other key, "le" | "ge") means this value must
    # be <= (or >=) the other key's effective value.
    ordered: tuple[tuple[str, str], ...] = field(default_factory=tuple)
    # "rewards" keys are shown on the console's Rewards screen.
    group: str | None = None


_MONEY_MIN, _MONEY_MAX = Decimal("1000"), Decimal("20000000")


def _reward(type_: str, default: object, description: str, **kw: Any) -> SettingSpec:
    return SettingSpec(type_, str(default), description, group="rewards", **kw)


EDITABLE_SETTINGS: dict[str, SettingSpec] = {
    # Outbound limits (N1). Defaults equal ``outbound_limit_service.TIER_LIMITS``
    # (tier table of 2026-12-09). Tiers 0 and 1 share one pair; tier 2 has its own
    # (it shared ``*_tier0_2`` with tiers 0 and 1 until migration 202612180005).
    "outbound_limit_per_tx_tier0_1": SettingSpec(
        "decimal", "50000.00", "Per-transfer limit, KYC tiers 0 and 1 (NGN)",
        min=_MONEY_MIN, max=_MONEY_MAX, ordered=(("outbound_limit_per_day_tier0_1", "le"),),
    ),
    "outbound_limit_per_day_tier0_1": SettingSpec(
        "decimal", "50000.00", "Daily limit, KYC tiers 0 and 1 (NGN)",
        min=_MONEY_MIN, max=_MONEY_MAX, ordered=(("outbound_limit_per_tx_tier0_1", "ge"),),
    ),
    "outbound_limit_per_tx_tier2": SettingSpec(
        "decimal", "100000.00", "Per-transfer limit, KYC tier 2 (NGN)",
        min=_MONEY_MIN, max=_MONEY_MAX, ordered=(("outbound_limit_per_day_tier2", "le"),),
    ),
    "outbound_limit_per_day_tier2": SettingSpec(
        "decimal", "200000.00", "Daily limit, KYC tier 2 (NGN)",
        min=_MONEY_MIN, max=_MONEY_MAX, ordered=(("outbound_limit_per_tx_tier2", "ge"),),
    ),
    "outbound_limit_per_tx_tier3": SettingSpec(
        "decimal", "5000000.00", "Per-transfer limit, KYC tier 3 (NGN)",
        min=_MONEY_MIN, max=_MONEY_MAX, ordered=(("outbound_limit_per_day_tier3", "le"),),
    ),
    "outbound_limit_per_day_tier3": SettingSpec(
        "decimal", "5000000.00", "Daily limit, KYC tier 3 (NGN)",
        min=_MONEY_MIN, max=_MONEY_MAX, ordered=(("outbound_limit_per_tx_tier3", "ge"),),
    ),
    "refund_approval_threshold": SettingSpec(
        "decimal", "50000.00", "Manual refunds above this amount need a second approver (NGN)",
        min=Decimal("1000"), max=Decimal("10000000"),
    ),
    "maker_checker_break_glass_enabled": SettingSpec(
        "bool", "true",
        "Lets a super admin approve their own request with a written reason (until a second approver exists)",
    ),
    "recall_forced_reversal_enabled": SettingSpec(
        "bool", "false",
        "Lets compliance reverse a transfer without the recipient's consent (two approvals)",
        request_permission="aml.rules.request", approve_permission="aml.rules.approve",
    ),
    "aml_engine_mode": SettingSpec(
        "enum", "off", "AML monitoring engine mode",
        choices=("off", "shadow", "live"),
        request_permission="aml.rules.request", approve_permission="aml.rules.approve",
    ),
    # Read by ``bank_suggest_service``. Each suggestion spends name checks, and
    # the Anchor sandbox names any number, so it ships off.
    "bank_suggest_enabled": SettingSpec(
        "bool", "false",
        "Suggest the recipient's bank from a typed account number (costs a name check per bank tried)",
    ),
    # Screening hook (AML Task 10, N12): onboarding screening after a BVN pass,
    # and which provider answers. The watch list runs regardless.
    "aml_screening_enabled": SettingSpec(
        "bool", "false", "Screen new customers after BVN verification",
        request_permission="aml.rules.request", approve_permission="aml.rules.approve",
    ),
    "aml_screening_provider": SettingSpec(
        "enum", "noop", "Sanctions and PEP screening provider",
        choices=("noop",),
        request_permission="aml.rules.request", approve_permission="aml.rules.approve",
    ),
    # Business customers framework (business plan 4.8). Every switch is off by
    # default; compliance owns the switches, ops the money limits. Production
    # has a second, env level stop (``BUSINESS_PRODUCTION_ALLOWED``).
    "business_enabled": SettingSpec(
        "bool", "false", "Business customers: master switch for every business route and webhook",
        request_permission="aml.rules.request", approve_permission="aml.rules.approve",
    ),
    "business_qr_enabled": SettingSpec(
        "bool", "false", "Business customers: merchant QR codes and paying a business",
        request_permission="aml.rules.request", approve_permission="aml.rules.approve",
    ),
    "business_anchor_mode": SettingSpec(
        "enum", "fake", "Business customers: which Anchor business client to use",
        choices=("fake", "sandbox", "live"),
        request_permission="aml.rules.request", approve_permission="aml.rules.approve",
    ),
    "business_identity_checker": SettingSpec(
        "enum", "noop", "Business customers: officer BVN and NIN check provider",
        choices=("noop", "fake"),
        request_permission="aml.rules.request", approve_permission="aml.rules.approve",
    ),
    "business_owner_threshold_percent": SettingSpec(
        "int", "5", "Business customers: ownership share (percent) that makes someone an owner we check",
        min=Decimal("1"), max=Decimal("25"),
        request_permission="aml.rules.request", approve_permission="aml.rules.approve",
    ),
    "business_daily_receive_limit": SettingSpec(
        "decimal", "10000000.00", "Business customers: most a business may receive in a day (NGN)",
        min=_MONEY_MIN, max=Decimal("100000000"),
    ),
    "business_balance_limit": SettingSpec(
        "decimal", "20000000.00", "Business customers: most a business account may hold (NGN)",
        min=_MONEY_MIN, max=Decimal("100000000"),
    ),
    # Virtual cards (plan 2026-12-10-virtual-cards, decisions C3, C5, C6). Read
    # through ``card_settings``; a bad stored value falls back to the default.
    "cards_enabled": SettingSpec(
        "bool", "false", "Virtual cards are open to users (create, fund, reveal)",
    ),
    "card_creation_fee": SettingSpec(
        "decimal", "1000.00", "One time fee to create a virtual card (NGN)",
        min=Decimal("0"), max=Decimal("10000"),
    ),
    "card_monthly_funding_limit": SettingSpec(
        "decimal", "200000.00", "Most a user can add to their card in a calendar month (NGN)",
        min=Decimal("1000"), max=Decimal("5000000"),
    ),
    "card_min_funding": SettingSpec(
        "decimal", "100.00", "Smallest amount a user can add to their card (NGN)",
        min=Decimal("100"), max=Decimal("10000"),
        ordered=(("card_monthly_funding_limit", "le"),),
    ),
    "card_min_tier": SettingSpec(
        "enum", "tier_2", "Lowest KYC tier that may hold a virtual card",
        choices=("tier_2", "tier_3"),
    ),
    # Savings pockets (plan 4.2, decisions P5 and P6). Defaults equal
    # ``setting_bounds.POCKET_DEFAULTS``; the feature flag itself is the
    # ``POCKETS_ENABLED`` env setting, not an app setting.
    "pockets_max_open": SettingSpec(
        "int", "10", "Most open savings pockets one user may have",
        min=Decimal("1"), max=Decimal("50"),
    ),
    "pocket_min_deposit": SettingSpec(
        "decimal", "100.00", "Smallest amount a user may add to a pocket at a time (NGN)",
        min=Decimal("1"), max=Decimal("100000"),
    ),
    "pocket_min_target": SettingSpec(
        "decimal", "1000.00", "Smallest target a pocket may have (NGN)",
        min=Decimal("100"), max=Decimal("10000000"),
    ),
    # Rewards (2026-12-14): referral, one off bonuses and weekly tasks. Read
    # through ``reward_settings``; cashback rates are ``cashback_rules`` rows
    # (``cashback_rule_service``). All of it is money, so all need approval.
    rewards.PER_FRIEND_KEY: _reward(
        "int",
        rewards.DEFAULT_PER_FRIEND,
        "Referral reward the inviter gets for each friend (NGN)",
        min=Decimal("1"),
        max=Decimal("5000"),
        ordered=((rewards.LIFETIME_CAP_KEY, "le"),),
    ),
    rewards.FRIEND_GETS_KEY: _reward(
        "int",
        rewards.DEFAULT_FRIEND_GETS,
        "Welcome amount the invited friend gets when they qualify, 0 for none (NGN)",
        min=Decimal("0"),
        max=Decimal("5000"),
    ),
    rewards.MIN_BILL_KEY: _reward(
        "int",
        rewards.DEFAULT_MIN_BILL,
        "Smallest bill that makes an invited friend qualify (NGN)",
        min=Decimal("100"),
        max=Decimal("100000"),
    ),
    rewards.DAILY_CAP_KEY: _reward(
        "int",
        rewards.DEFAULT_DAILY_CAP,
        "Most friends one inviter is paid for in a day",
        min=Decimal("1"),
        max=Decimal("100"),
    ),
    rewards.LIFETIME_CAP_KEY: _reward(
        "int",
        rewards.DEFAULT_LIFETIME_CAP,
        "Most one inviter can ever earn from referral rewards, in total. A friend who qualifies "
        "over it is never paid, even if it is raised later (NGN)",
        min=Decimal("1"),
        max=Decimal("5000000"),
        ordered=((rewards.PER_FRIEND_KEY, "ge"),),
    ),
    rewards.MILESTONES_KEY: _reward(
        "milestones",
        rewards.DEFAULT_MILESTONES,
        "One off bonuses on top of the per friend reward",
    ),
    rewards.TASK_TRANSFER_ENABLED_KEY: _reward(
        "bool",
        "true",
        "Weekly task: Make your first transfer is offered",
    ),
    rewards.TASK_TRANSFER_REWARD_KEY: _reward(
        "int",
        rewards.DEFAULT_TASK_TRANSFER_REWARD,
        "Weekly task reward for the first transfer (NGN)",
        min=Decimal("1"),
        max=Decimal("5000"),
    ),
    rewards.TASK_MIN_TRANSFER_KEY: _reward(
        "int",
        rewards.DEFAULT_TASK_MIN_TRANSFER,
        "Smallest transfer that completes the weekly transfer task (NGN)",
        min=Decimal("100"),
        max=Decimal("1000000"),
    ),
}
# ``aml_sla_*`` keys are registered by the cases PR (Task 8), when their meaning
# exists; registering them here now would be guessing.


@dataclass
class SettingChange:
    key: str
    before: str
    after: str


def _spec(key: str) -> SettingSpec:
    spec = EDITABLE_SETTINGS.get(key)
    if spec is None:
        raise SettingError("SETTING_UNKNOWN", 404, "That setting does not exist.")
    return spec


def _bad(message: str, key: str) -> SettingError:
    return SettingError("SETTING_INVALID", 422, message, {"key": key})


def normalize(spec: SettingSpec, key: str, value: Any) -> str:
    """Return the canonical string for ``value`` or raise ``SETTING_INVALID``."""
    if spec.type == "bool":
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            return value.strip().lower()
        raise _bad("Must be true or false.", key)
    if spec.type == "enum":
        text = str(value).strip().lower() if isinstance(value, str) else ""
        if text not in spec.choices:
            raise _bad(f"Must be one of: {', '.join(spec.choices)}.", key)
        return text
    if spec.type == "milestones":
        if not isinstance(value, str):
            raise _bad("Must be a list like 3:500,5:1000, or empty.", key)
        try:
            return rewards.format_milestones(rewards.parse_milestones(value))
        except ValueError as exc:
            raise _bad(str(exc), key) from None
    if isinstance(value, bool) or value is None or not isinstance(value, int | float | str):
        raise _bad("Must be a number.", key)
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        raise _bad("Must be a number.", key) from None
    if not number.is_finite():
        raise _bad("Must be a finite number.", key)
    if spec.type == "int":
        if number != number.to_integral_value():
            raise _bad("Must be a whole number.", key)
        out = Decimal(int(number))
    else:
        if number != number.quantize(Decimal("0.01")):
            raise _bad("At most two decimal places.", key)
        out = number.quantize(Decimal("0.01"))
    if spec.min is not None and out < spec.min:
        raise _bad(f"Must be at least {spec.min}.", key)
    if spec.max is not None and out > spec.max:
        raise _bad(f"Must be at most {spec.max}.", key)
    return str(int(out)) if spec.type == "int" else format(out, "f")


def _write(db: Session, key: str, value: str, actor: AdminUser) -> None:
    row = db.get(AppSetting, key)
    if row is None:
        db.add(AppSetting(key=key, value=value, updated_by=actor.id))
    else:
        row.value = value
        row.updated_by = actor.id


class AppSettingAdminService:
    @staticmethod
    def current(db: Session, key: str) -> str:
        """The stored value, or the registered default. Never cached (this is the
        write path)."""
        spec = _spec(key)
        row = db.get(AppSetting, key)
        return row.value if row is not None else spec.default

    @classmethod
    def validate(cls, db: Session, key: str, value: Any) -> str:
        """Type, bounds and ordering against the other limit of the same tier."""
        spec = _spec(key)
        canonical = normalize(spec, key, value)
        for other_key, relation in spec.ordered:
            other = Decimal(cls.current(db, other_key))
            mine = Decimal(canonical)
            if relation == "le" and mine > other:
                raise _bad(f"Cannot be above {other_key} (currently {other}).", key)
            if relation == "ge" and mine < other:
                raise _bad(f"Cannot be below {other_key} (currently {other}).", key)
        return canonical

    @classmethod
    def apply(
        cls, db: Session, *, actor: AdminUser, key: str, value: Any, reason: str,
        approval_id: Any = None, request: Any = None,
    ) -> SettingChange:
        """Validate and write one setting plus its audit row. Flushes, does not
        commit (the caller owns the transaction)."""
        canonical = cls.validate(db, key, value)
        before = cls.current(db, key)
        if key == rewards.MILESTONES_KEY:
            since = db.get(AppSetting, rewards.MILESTONES_SINCE_KEY)
            starts = rewards.next_since(
                before, canonical, since.value if since else None,
                now=int(datetime.now(UTC).timestamp()),
            )
            _write(db, rewards.MILESTONES_SINCE_KEY, starts, actor)
        _write(db, key, canonical, actor)
        AdminAuditService.record(
            db, actor=actor, action="setting.change", target_type="setting", target_id=key,
            before={"value": before}, after={"value": canonical}, reason=reason,
            approval_id=approval_id, request=request,
        )
        return SettingChange(key=key, before=before, after=canonical)

    @classmethod
    def set(
        cls, db: Session, *, actor: AdminUser, key: str, value: Any, reason: str,
        request: Any = None,
    ) -> SettingChange | AdminApproval:
        """Change a setting now, or ask for the change when the key needs a second
        person. Raises ``SettingError`` (422 bad value, 404 unknown key, 403 role)."""
        spec = _spec(key)
        if not has_permission(actor.role, spec.request_permission):
            raise SettingError(
                "ADMIN_FORBIDDEN", 403, "Your role does not allow this action",
                {"permission": spec.request_permission},
            )
        canonical = cls.validate(db, key, value)
        if canonical == cls.current(db, key):
            raise SettingError(
                "SETTING_UNCHANGED", 409, "That is already the current value.", {"key": key}
            )
        if spec.needs_approval:
            from app.services.admin_approval_service import AdminApprovalService  # noqa: PLC0415

            return AdminApprovalService.request(
                db, actor=actor, action_type="setting.change",
                payload={"key": key, "value": canonical}, reason=reason, request=request,
            )
        try:
            change = cls.apply(db, actor=actor, key=key, value=canonical, reason=reason, request=request)
            db.commit()
        except Exception:
            db.rollback()
            raise
        return change

    @classmethod
    def describe_all(cls, db: Session) -> list[dict]:
        pending = {
            a.payload.get("key"): str(a.id)
            for a in db.query(AdminApproval)
            .filter(AdminApproval.action_type == "setting.change", AdminApproval.status == "pending")
            .all()
        }
        rows = {r.key: r for r in db.query(AppSetting).filter(AppSetting.key.in_(EDITABLE_SETTINGS)).all()}
        out = []
        for key, spec in EDITABLE_SETTINGS.items():
            row = rows.get(key)
            out.append({
                "key": key,
                "description": spec.description,
                "type": spec.type,
                "value": row.value if row is not None else spec.default,
                "default": spec.default,
                "is_default": row is None,
                "min": str(spec.min) if spec.min is not None else None,
                "max": str(spec.max) if spec.max is not None else None,
                "choices": list(spec.choices) or None,
                "group": spec.group,
                "needs_approval": spec.needs_approval,
                "request_permission": spec.request_permission,
                "pending_approval_id": pending.get(key),
                "updated_at": row.updated_at.astimezone(UTC).isoformat()
                if row is not None and row.updated_at else None,
            })
        return out


