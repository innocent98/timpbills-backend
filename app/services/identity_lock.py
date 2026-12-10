"""Profile fields fixed by identity verification (UI gap 19).

Adebayo's decision (2026-12-09, "Lock it (A)"): once BVN-verified, the profile
name is the BVN legal name and cannot be edited; there is no separate preferred
name. The rule, in one place so /auth/me and PATCH /auth/me cannot disagree:

* verified    = ``kyc_level`` tier 2 or above (a BVN pass sets tier 2;
  ``kyc_service._TIER_AFTER_PASS["bvn"]``).
* full_name   locked when verified.
* gender      locked when verified AND the BVN record gave a gender.
* date_of_birth locked from tier 1 once set (existing rule: betting's 18+
  check reads it). Stricter than BVN, kept as is.
* address     never locked.

The legal name is read from the BVN identity stored on the Anchor account row
(first, middle, last), never stored twice. It is absent for users whose BVN
passed outside the Anchor rollout gate (nothing was stored then).
"""

from dataclasses import dataclass
from typing import Any

from app.db.models.user import KycLevel, User

VERIFIED_TIER = KycLevel.tier_2

# Fixed order: also the order PATCH checks in, so the first refusal is stable.
_ORDER = ("full_name", "date_of_birth", "gender")

_MESSAGES = {
    "full_name": (
        "FULL_NAME_LOCKED",
        "Your name comes from your BVN and cannot be changed. Contact support.",
    ),
    "date_of_birth": (
        "DATE_OF_BIRTH_LOCKED",
        "Your date of birth cannot be changed after verification. Contact support.",
    ),
    "gender": (
        "GENDER_LOCKED",
        "Your gender comes from your BVN and cannot be changed. Contact support.",
    ),
}


@dataclass(frozen=True)
class FieldLocked(Exception):
    field: str
    code: str
    message: str


def _title(raw: str) -> str:
    return " ".join(t[:1].upper() + t[1:].lower() for t in raw.split())


def legal_name_from_parts(first: Any, middle: Any, last: Any) -> str | None:
    parts = [str(p) for p in (first, middle, last) if p and str(p).strip()]
    return _title(" ".join(parts)) if parts else None


def legal_name(user: User) -> str | None:
    acct = user.anchor_account
    if acct is None:
        return None
    return legal_name_from_parts(acct.first_name, acct.middle_name, acct.last_name)


def bvn_gender(user: User) -> str | None:
    acct = user.anchor_account
    raw = (acct.gender or "").strip().lower() if acct is not None else ""
    return raw or None


def is_verified(user: User) -> bool:
    return user.kyc_level.numeric >= VERIFIED_TIER.numeric


def locked_fields(user: User) -> list[str]:
    verified = is_verified(user)
    locked = {
        "full_name": verified,
        "date_of_birth": user.date_of_birth is not None and user.kyc_level != KycLevel.tier_0,
        "gender": verified and bvn_gender(user) is not None,
    }
    return [f for f in _ORDER if locked[f]]


def identity(user: User) -> dict:
    verified = is_verified(user)
    return {
        "verified": verified,
        "source": "bvn" if verified else None,
        "legal_name": legal_name(user) if verified else None,
        "locked_fields": locked_fields(user),
    }


def check_update(user: User, update: dict) -> None:
    """Raise ``FieldLocked`` for the first locked field the update would change.
    Sending a locked field with its current value is allowed (a full-form save)."""
    locked = set(locked_fields(user))
    for field in _ORDER:
        if field in locked and field in update and update[field] != getattr(user, field):
            code, message = _MESSAGES[field]
            raise FieldLocked(field=field, code=code, message=message)
