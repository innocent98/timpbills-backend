"""Readers for the business customers switches (business plan 4.8).

Every switch defaults OFF and is read fail closed: a missing or garbage value
means off, ``fake`` or ``noop``. Two env level stops sit above the app settings
so a stray admin change cannot turn the framework on where it must not run:

* on production the framework is off unless ``BUSINESS_PRODUCTION_ALLOWED``;
* the Anchor business client is ``fake`` unless the stored mode is listed in
  ``BUSINESS_ANCHOR_MODES_ALLOWED`` (Adebayo's go per environment).
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models._enums import BusinessRegistrationType
from app.services.app_setting_service import AppSettingService
from app.services.setting_bounds import read_bounded_decimal

ENABLED = "business_enabled"
QR_ENABLED = "business_qr_enabled"
ANCHOR_MODE = "business_anchor_mode"
IDENTITY_CHECKER = "business_identity_checker"
ALLOWED_REGISTRATION_TYPES = "business_allowed_registration_types"
OWNER_THRESHOLD_PERCENT = "business_owner_threshold_percent"
DAILY_RECEIVE_LIMIT = "business_daily_receive_limit"
BALANCE_LIMIT = "business_balance_limit"

ANCHOR_MODES = ("fake", "sandbox", "live")
IDENTITY_CHECKERS = ("noop", "fake")
# B2: registered business names and private limited companies only. Not admin
# editable: widening it is a product and Anchor (K1) decision, made in code.
DEFAULT_REGISTRATION_TYPES = (
    BusinessRegistrationType.Business_Name.value,
    BusinessRegistrationType.Private_Incorporated.value,
)
DEFAULT_OWNER_THRESHOLD = 5
DEFAULT_DAILY_RECEIVE_LIMIT = Decimal("10000000.00")
DEFAULT_BALANCE_LIMIT = Decimal("20000000.00")
_LIMIT_LO, _LIMIT_HI = Decimal("1000"), Decimal("100000000")


def _env_allows_framework() -> bool:
    if settings.ENVIRONMENT.strip().lower() == "production":
        return bool(settings.BUSINESS_PRODUCTION_ALLOWED)
    return True


def _store(db: Session) -> AppSettingService:
    return AppSettingService(db=db)


def business_enabled(db: Session) -> bool:
    return _env_allows_framework() and _store(db).get_bool(ENABLED, default=False)


def business_qr_enabled(db: Session) -> bool:
    """Merchant codes need the master switch too."""
    return business_enabled(db) and _store(db).get_bool(QR_ENABLED, default=False)


def _allowed_anchor_modes() -> set[str]:
    return {m.strip().lower() for m in settings.BUSINESS_ANCHOR_MODES_ALLOWED.split(",")} | {"fake"}


def anchor_mode(db: Session) -> str:
    mode = _store(db).get_str(ANCHOR_MODE, default="fake").strip().lower()
    if mode not in ANCHOR_MODES or mode not in _allowed_anchor_modes():
        return "fake"
    return mode


def identity_checker(db: Session) -> str:
    name = _store(db).get_str(IDENTITY_CHECKER, default="noop").strip().lower()
    return name if name in IDENTITY_CHECKERS else "noop"


def allowed_registration_types(db: Session) -> tuple[str, ...]:
    raw = _store(db).get_str(
        ALLOWED_REGISTRATION_TYPES, default=",".join(DEFAULT_REGISTRATION_TYPES)
    )
    known = {t.value for t in BusinessRegistrationType}
    picked = tuple(t.strip() for t in raw.split(",") if t.strip() in known)
    return picked or DEFAULT_REGISTRATION_TYPES


def owner_threshold_percent(db: Session) -> int:
    try:
        value = _store(db).get_int(OWNER_THRESHOLD_PERCENT, default=DEFAULT_OWNER_THRESHOLD)
    except ValueError:
        return DEFAULT_OWNER_THRESHOLD
    return value if 1 <= value <= 25 else DEFAULT_OWNER_THRESHOLD


def daily_receive_limit(db: Session) -> Decimal:
    return read_bounded_decimal(
        _store(db),
        DAILY_RECEIVE_LIMIT,
        default=DEFAULT_DAILY_RECEIVE_LIMIT,
        lo=_LIMIT_LO,
        hi=_LIMIT_HI,
    )


def balance_limit(db: Session) -> Decimal:
    return read_bounded_decimal(
        _store(db), BALANCE_LIMIT, default=DEFAULT_BALANCE_LIMIT, lo=_LIMIT_LO, hi=_LIMIT_HI
    )
