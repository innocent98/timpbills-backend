"""Card settings and the feature flag (virtual cards plan 4.2, Task C2).

Every value is read through the bounded readers: a garbage or out of range
row falls back to the registered default (``EDITABLE_SETTINGS``) instead of
switching a limit off. The flag fails closed: any error reading it means
"cards are off". The Anchor product name is per environment, so it is an env
setting (``ANCHOR_CARD_PRODUCT_NAME``), not a row.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import settings as env
from app.db.models.user import KycLevel
from app.services.app_setting_admin_service import EDITABLE_SETTINGS
from app.services.app_setting_service import AppSettingService
from app.services.setting_bounds import read_bounded_decimal

_log = logging.getLogger(__name__)

ENABLED_KEY = "cards_enabled"
FEE_KEY = "card_creation_fee"
MONTHLY_LIMIT_KEY = "card_monthly_funding_limit"
MIN_FUNDING_KEY = "card_min_funding"
MIN_TIER_KEY = "card_min_tier"


@dataclass(frozen=True)
class CardSettings:
    enabled: bool
    creation_fee: Decimal
    monthly_funding_limit: Decimal
    min_funding: Decimal
    min_tier: KycLevel
    product_name: str | None

    def tier_allows(self, level: KycLevel | None) -> bool:
        """Decision C3: tier 2 and above (or the configured minimum)."""
        return level is not None and level.numeric >= self.min_tier.numeric


def _decimal(svc: AppSettingService, key: str) -> Decimal:
    spec = EDITABLE_SETTINGS[key]
    return read_bounded_decimal(svc, key, default=Decimal(spec.default), lo=spec.min, hi=spec.max)


def _min_tier(svc: AppSettingService) -> KycLevel:
    spec = EDITABLE_SETTINGS[MIN_TIER_KEY]
    raw = svc.get_str(MIN_TIER_KEY, default=spec.default)
    if raw not in spec.choices:
        _log.error("app_setting %s=%r is not allowed; using %s", MIN_TIER_KEY, raw, spec.default)
        raw = spec.default
    return KycLevel(raw)


def cards_enabled(db: Session) -> bool:
    """The feature flag. Off unless a row says exactly ``true``; off on error."""
    try:
        return AppSettingService(db=db).get_bool(ENABLED_KEY, default=False)
    except SQLAlchemyError:
        _log.error("app_setting %s could not be read; cards treated as off", ENABLED_KEY)
        return False


def load(db: Session) -> CardSettings:
    svc = AppSettingService(db=db)
    fee = _decimal(svc, FEE_KEY)
    monthly = _decimal(svc, MONTHLY_LIMIT_KEY)
    min_funding = _decimal(svc, MIN_FUNDING_KEY)
    if min_funding > monthly:
        default = Decimal(EDITABLE_SETTINGS[MIN_FUNDING_KEY].default)
        _log.error("card_min_funding is above the monthly limit; using %s", default)
        min_funding = default
    product = (env.ANCHOR_CARD_PRODUCT_NAME or "").strip() or None
    return CardSettings(
        enabled=cards_enabled(db),
        creation_fee=fee,
        monthly_funding_limit=monthly,
        min_funding=min_funding,
        min_tier=_min_tier(svc),
        product_name=product,
    )
