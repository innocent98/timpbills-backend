"""Officer identity checks (business plan 4.3, B17).

``OfficerIdentityChecker.check`` answers whether an officer's BVN (and NIN when
given) belongs to the name and date of birth we were given. B17: Anchor's KYB
is the first check, so the default is ``NoopIdentityChecker`` (``not_run``).
``FakeIdentityChecker`` is for tests and staging, scripted by the BVN's last
digit. A paid lookup (for example Dojah) plugs in here later without new design.

The plain BVN and NIN are passed in for the one call and never stored or logged.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.orm import Session

from app.db.models._enums import OfficerIdentityCheck
from app.db.models.business_officer import BusinessOfficer


@dataclass(frozen=True)
class IdentityCheckResult:
    status: OfficerIdentityCheck
    reason: str | None = None  # internal, never shown to a customer


class OfficerIdentityChecker(Protocol):
    def check(
        self, officer: BusinessOfficer, *, bvn: str, nin: str | None = None
    ) -> IdentityCheckResult: ...


class NoopIdentityChecker:
    def check(
        self, officer: BusinessOfficer, *, bvn: str, nin: str | None = None
    ) -> IdentityCheckResult:
        return IdentityCheckResult(OfficerIdentityCheck.not_run)


class FakeIdentityChecker:
    """Last digit of the BVN: ``0`` mismatch, ``9`` failed (provider error),
    anything else matched. Placeholder BVNs only."""

    def check(
        self, officer: BusinessOfficer, *, bvn: str, nin: str | None = None
    ) -> IdentityCheckResult:
        last = bvn.strip()[-1:]
        if last == "0":
            return IdentityCheckResult(OfficerIdentityCheck.mismatch, "fake: name or date of birth")
        if last == "9":
            return IdentityCheckResult(OfficerIdentityCheck.failed, "fake: provider error")
        return IdentityCheckResult(OfficerIdentityCheck.matched)


def select_identity_checker(db: Session) -> OfficerIdentityChecker:
    from app.services.business_settings import identity_checker

    return FakeIdentityChecker() if identity_checker(db) == "fake" else NoopIdentityChecker()
