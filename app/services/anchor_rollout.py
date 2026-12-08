"""Per-user Anchor rollout gate (phase 7, L1).

``anchor_enabled_for`` replaces every user-facing ``settings.ANCHOR_ENABLED``
check. Background settlement (webhooks, sweeps, reconciler, outbox tasks) keeps
the global flag and must never call this: money already at Anchor always settles.

Two app settings, both DB rows (no deploy needed):
  ``anchor_rollout``          off | staff | public. Absent or unknown = staff.
  ``anchor_staff_user_ids``   comma list of user UUIDs. Absent = empty.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Literal
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import User
from app.services.app_setting_service import AppSettingService

log = logging.getLogger(__name__)

RolloutMode = Literal["off", "staff", "public"]

ROLLOUT_KEY = "anchor_rollout"
STAFF_IDS_KEY = "anchor_staff_user_ids"

# Fail closed: an absent or unreadable row means staff only. Tests flip this to
# "public" in conftest so legacy Anchor tests keep their meaning; production never does.
_DEFAULT_MODE: RolloutMode = "staff"
_MODES = ("off", "staff", "public")

# Hashes of raw lists already warned about (log once per distinct bad list).
_warned: set[str] = set()


def rollout_mode(db: Session) -> RolloutMode:
    raw = AppSettingService(db=db).get_str(ROLLOUT_KEY, default="")
    mode = raw.strip().lower()
    return mode if mode in _MODES else _DEFAULT_MODE  # type: ignore[return-value]


def _staff_ids(db: Session) -> set[str]:
    raw = AppSettingService(db=db).get_str(STAFF_IDS_KEY, default="")
    ids: set[str] = set()
    bad = 0
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(str(UUID(part)))
        except ValueError:
            bad += 1
    if bad:
        digest = hashlib.sha256(raw.encode()).hexdigest()
        if digest not in _warned:
            _warned.add(digest)
            log.warning("anchor_staff_user_ids has %d malformed entries (ignored)", bad)
    return ids


def anchor_enabled_for(db: Session, user: User) -> bool:
    """True when the env flag is on AND the rollout lets this user in."""
    if not settings.ANCHOR_ENABLED:
        return False
    mode = rollout_mode(db)
    if mode == "public":
        return True
    if mode == "off":
        return False
    return str(user.id) in _staff_ids(db)


def public_switch_on(db: Session) -> bool:
    """L12/L13: the env flag is on AND the rollout row says ``public``. Staff and
    off modes change nothing for the public. Never use this to gate settlement."""
    return bool(settings.ANCHOR_ENABLED) and rollout_mode(db) == "public"


# Account states on the way to active, where the user has nothing left to do.
_OPENING_STATUSES = (
    AnchorAccountStatus.customer_pending,
    AnchorAccountStatus.kyc_pending,
    AnchorAccountStatus.kyc_error,
    AnchorAccountStatus.account_pending,
    AnchorAccountStatus.number_pending,
)


def balance_moving(db: Session, user_id: UUID) -> bool:
    """A user whose wallet is still on Paystack but whose Anchor account is
    active (the migration is queued or retrying) or is being opened with a BVN
    already stored. They must see "we are moving your balance", not a request to
    verify a BVN they already gave."""
    row = db.query(AnchorAccount.status).filter(AnchorAccount.user_id == user_id).first()
    if row is None:
        return False
    if row[0] == AnchorAccountStatus.active:
        return True
    if row[0] not in _OPENING_STATUSES:
        return False
    bidx = db.query(User.bvn_bidx).filter(User.id == user_id).scalar()
    return bidx is not None
