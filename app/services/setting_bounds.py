"""Safe readers for money settings on a hot path.

A value is validated when it is WRITTEN (``AppSettingAdminService``). These readers
re-check it when it is READ, because a row can also be changed by a script or a
migration: a garbage or out-of-range value then falls back to the default (and is
logged) instead of failing every transfer or switching a limit off.
"""
from __future__ import annotations

import logging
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
