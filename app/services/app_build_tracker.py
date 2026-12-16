"""Last seen app build (finding h).

Every authenticated request passes through ``get_current_user``, which already
loads the user row. ``record_last_seen`` decides from that row alone (no extra
read) and writes at most once an hour per user, or at once when the build or
platform changed. A missing or unparseable ``X-App-Version`` is stored as a NULL
build with a fresh ``last_seen_at``: an active pre-R1 build, which is exactly
who the update notice targets.

Recording is best effort. A failed write is logged and dropped; it never fails
or slows the request it rode on.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.user import User
from app.services.app_version_gate import MIN_BUILD_KEYS, parse_build

RECORD_INTERVAL = timedelta(hours=1)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _platform(header: str | None) -> str | None:
    key = (header or "").strip().lower()
    return key if key in MIN_BUILD_KEYS else None


def _write(
    db: Session, user_id: UUID, build: int | None, platform: str | None, now: datetime
) -> None:
    db.execute(
        update(User)
        .where(User.id == user_id)
        .values(last_seen_app_build=build, last_seen_app_platform=platform, last_seen_at=now)
        .execution_options(synchronize_session=False)
    )
    db.commit()


def record_last_seen(
    db: Session,
    user: User,
    version_header: str | None,
    platform_header: str | None,
    now: datetime | None = None,
) -> bool:
    """Record the caller's build. Returns True when a row was written."""
    try:
        now = now or datetime.now(UTC)
        build = parse_build(version_header)
        platform = _platform(platform_header)
        seen: datetime | None = user.last_seen_at  # type: ignore[assignment]
        unchanged = user.last_seen_app_build == build and user.last_seen_app_platform == platform
        if seen is not None and unchanged and now - _aware(seen) < RECORD_INTERVAL:
            return False
        user_id: UUID = user.id  # type: ignore[assignment]  # read before commit expires it
        _write(db, user_id, build, platform, now)
        return True
    except Exception:
        log.warning("app_build_tracker: could not record last seen build", exc_info=True)
        try:
            db.rollback()
        except Exception:
            pass
        return False
