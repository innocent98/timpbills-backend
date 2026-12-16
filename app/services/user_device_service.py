"""Record which app install a user signs in from (AML plan Task 6a, N14, R09).

Called from ``get_current_user`` after ``record_last_seen``. Writes at most once
an hour per (user, device) per process: a small in-process cache stops the
read on every request, and the unique key keeps one row per pair even when
several processes write. Best effort, like the build tracker: a failed write
is logged and dropped and never fails the request.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.logger import log
from app.core.request_context import RequestContext
from app.db.models.customer_security import SecurityEvent
from app.db.models.user_device import UserDevice

RECORD_INTERVAL = timedelta(hours=1)
# X-Device-Id is client chosen: a user rotating it cannot grow the table (or
# the device-sharing signal) without bound. Known installs keep updating.
MAX_DEVICES_PER_USER = 20
_CACHE_MAX = 10_000
_cache: dict[tuple[str, str], datetime] = {}


def clear_cache() -> None:
    _cache.clear()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def record_device(
    db: Session,
    user_id: UUID,
    ctx: RequestContext | None,
    now: datetime | None = None,
) -> bool:
    """Upsert the (user, device) row. Returns True when a row was written."""
    if ctx is None or not ctx.device_id:
        return False
    now = now or datetime.now(UTC)
    key = (str(user_id), ctx.device_id)
    last = _cache.get(key)
    if last is not None and now - last < RECORD_INTERVAL:
        return False
    try:
        row = (
            db.query(UserDevice)
            .filter(UserDevice.user_id == user_id, UserDevice.device_id == ctx.device_id)
            .first()
        )
        if row is not None and now - _aware(row.last_seen_at) < RECORD_INTERVAL:
            _remember(key, _aware(row.last_seen_at))
            return False
        if row is None:
            known = db.query(UserDevice.id).filter(UserDevice.user_id == user_id).count()
            if known >= MAX_DEVICES_PER_USER:
                _remember(key, now)
                return False
            if known:
                # A further install, not the first one (AML rule R15).
                db.add(
                    SecurityEvent(
                        user_id=user_id,
                        kind="new_device",
                        detail={"platform": ctx.app_platform},
                        created_at=now,
                    )
                )
            db.add(
                UserDevice(
                    user_id=user_id,
                    device_id=ctx.device_id,
                    first_seen_at=now,
                    last_seen_at=now,
                    last_ip=ctx.ip_address,
                    app_build=ctx.app_build,
                    app_platform=ctx.app_platform,
                )
            )
        else:
            row.last_seen_at = now
            row.last_ip = ctx.ip_address
            row.app_build = ctx.app_build
            row.app_platform = ctx.app_platform
        db.commit()
        _remember(key, now)
        return True
    except Exception:
        # Includes a unique-key race with another process: that one wrote it.
        log.warning("user_device_service: could not record device", exc_info=True)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False


def _remember(key: tuple[str, str], at: datetime) -> None:
    if len(_cache) >= _CACHE_MAX:
        _cache.clear()
    _cache[key] = at
