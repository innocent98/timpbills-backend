"""Minimum app version gate (phase 7, L4).

The app sends ``X-App-Version: <version>+<build>`` and ``X-App-Platform: ios|android``
on every request (mobile R1). Money and account routes refuse a build below the
platform minimum with 426 ``APP_UPDATE_REQUIRED``. Store builds before R1 send no
header at all, so a missing or unparseable header counts as "too old" whenever a
minimum is set.

Minimums are app settings (DB rows, no deploy): ``min_app_build_ios`` and
``min_app_build_android``. Absent, empty, non-numeric or 0 means off. A request
with no known platform is held to the higher of the two.
"""

from __future__ import annotations

import time

from sqlalchemy.orm import Session

from app.services.app_setting_service import AppSettingService

MIN_BUILD_KEYS = {"ios": "min_app_build_ios", "android": "min_app_build_android"}

APP_UPDATE_REQUIRED_CODE = "APP_UPDATE_REQUIRED"
APP_UPDATE_REQUIRED_MESSAGE = "Please update Timpbills to continue."

_TTL_SECONDS = 60.0
# platform key -> (minimum, expires_at_monotonic). Module level so the 60 s
# cache spans requests (AppSettingService caches per instance only).
_cache: dict[str, tuple[int, float]] = {}


def clear_cache() -> None:
    _cache.clear()


def _read_min(db: Session, key: str) -> int:
    now = time.monotonic()
    hit = _cache.get(key)
    if hit is not None and hit[1] > now:
        return hit[0]
    raw = AppSettingService(db=db).get_str(key, default="")
    try:
        value = max(0, int(raw))
    except ValueError:
        value = 0
    _cache[key] = (value, now + _TTL_SECONDS)
    return value


def parse_build(header: str | None) -> int | None:
    """``1.2.8+11`` -> 11. Anything else -> None (treated as missing)."""
    if not header or "+" not in header:
        return None
    build = header.rsplit("+", 1)[1].strip()
    if not (build.isascii() and build.isdigit()):
        return None
    return int(build)


def minimum_for(db: Session, platform: str | None) -> int:
    key = (platform or "").strip().lower()
    if key in MIN_BUILD_KEYS:
        return _read_min(db, MIN_BUILD_KEYS[key])
    return max(_read_min(db, k) for k in MIN_BUILD_KEYS.values())


def is_supported(db: Session, version_header: str | None, platform_header: str | None) -> bool:
    minimum = minimum_for(db, platform_header)
    if minimum <= 0:
        return True
    build = parse_build(version_header)
    return build is not None and build >= minimum
