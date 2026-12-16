"""Safe readers for money settings on a hot path.

A value is validated when it is WRITTEN (``AppSettingAdminService``). These readers
re-check it when it is READ, because a row can also be changed by a script or a
migration: a garbage or out-of-range value then falls back to the default (and is
logged) instead of failing every transfer or switching a limit off.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal

from app.services.app_setting_service import AppSettingMissing, AppSettingService

_log = logging.getLogger(__name__)


def read_bounded_decimal(
    settings: AppSettingService, key: str, *, default: Decimal, lo: Decimal, hi: Decimal
) -> Decimal:
    try:
        value = settings.get_decimal(key, default=default)
    except AppSettingMissing:
        _log.error("app_setting %s is not a number; using the default %s", key, default)
        return default
    if not value.is_finite() or value < lo or value > hi:
        _log.error("app_setting %s=%s is outside [%s, %s]; using the default %s", key, value, lo, hi, default)
        return default
    return value


def read_bounded_int(
    settings: AppSettingService, key: str, *, default: int, lo: int, hi: int
) -> int:
    value = read_bounded_decimal(
        settings, key, default=Decimal(default), lo=Decimal(lo), hi=Decimal(hi)
    )
    if value != value.to_integral_value():
        _log.error("app_setting %s=%s is not a whole number; using %s", key, value, default)
        return default
    return int(value)


# Savings pockets (plan 4.2). Bounds equal the ``EDITABLE_SETTINGS`` specs.
@dataclass(frozen=True)
class PocketLimits:
    max_open: int
    min_deposit: Decimal
    min_target: Decimal


POCKET_DEFAULTS = PocketLimits(
    max_open=10, min_deposit=Decimal("100.00"), min_target=Decimal("1000.00")
)


def read_pocket_limits(settings: AppSettingService) -> PocketLimits:
    return PocketLimits(
        max_open=read_bounded_int(
            settings, "pockets_max_open", default=POCKET_DEFAULTS.max_open, lo=1, hi=50
        ),
        min_deposit=read_bounded_decimal(
            settings,
            "pocket_min_deposit",
            default=POCKET_DEFAULTS.min_deposit,
            lo=Decimal("1"),
            hi=Decimal("100000"),
        ),
        min_target=read_bounded_decimal(
            settings,
            "pocket_min_target",
            default=POCKET_DEFAULTS.min_target,
            lo=Decimal("100"),
            hi=Decimal("10000000"),
        ),
    )
