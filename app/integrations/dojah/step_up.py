"""Dojah result for a customer step-up check (N18, Night Shield and Large
amount check).

The app runs the step-up widget (``DOJAH_STEP_UP_WIDGET_ID``: liveness plus a
selfie match to a BVN photo) with a reference the backend minted; the backend
then reads the result from Dojah by that reference with the same endpoint as
KYC (``GET /api/v1/kyc/verification``). The app's own "passed" is never
trusted.

Unlike KYC, a step-up keeps the numeric face match score: the service requires
it to meet ``DOJAH_FACE_MATCH_THRESHOLD`` and fails closed when Dojah returns
none. The BVN on the result is a ``SecretStr`` and is only compared by blind
index with the one bound to the user at KYC.
"""

import math
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import SecretStr

_Status = Literal["success", "pending", "failed"]

_STATUS_MAP: dict[str, _Status] = {
    "Completed": "success",
    "Pending": "pending",
    "Ongoing": "pending",
    "Failed": "failed",
    "Abandoned": "failed",
}

# Dojah has used each of these names for the selfie-to-ID confidence (0 to 100).
_SCORE_KEYS = ("match_score", "confidence_value", "confidence")


@dataclass(frozen=True)
class StepUpCheckResult:
    reference_id: str
    status: _Status
    verification_type: str | None
    liveness_passed: bool
    match_score: float | None
    id_number: SecretStr | None
    # ``government_data.status``: Dojah found the BVN record. Defaults to
    # False so a result that does not say fails the judge.
    id_verified: bool = False
    # The widget that ran, when Dojah reports it (checked against ours).
    widget_id: str | None = None


class StepUpProvider(Protocol):
    async def fetch_step_up(self, *, reference_id: str) -> StepUpCheckResult: ...


def _score(selfie: dict) -> float | None:
    for key in _SCORE_KEYS:
        value = selfie.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            score = float(value)
        except (TypeError, ValueError):
            continue
        # Only a finite score on Dojah's 0 to 100 scale counts.
        return score if math.isfinite(score) and 0 <= score <= 100 else None
    return None


def parse_step_up(payload: dict[str, Any]) -> StepUpCheckResult:
    entity = payload.get("entity")
    if not isinstance(entity, dict):
        entity = payload
    status = _STATUS_MAP.get(str(entity.get("verification_status", "")), "pending")
    data = entity.get("data") or {}
    selfie = data.get("selfie") or {}
    gov = data.get("government_data") or {}
    vt = str(entity.get("verification_type", "")).lower() or None
    records = gov.get("data") or {}
    record = ((records.get(vt) if vt else None) or records.get("bvn") or {}).get("entity") or {}
    id_value = record.get(vt or "bvn") or record.get("bvn")
    return StepUpCheckResult(
        reference_id=str(entity.get("reference_id") or ""),
        status=status,
        verification_type=vt,
        liveness_passed=selfie.get("status") is True,
        match_score=_score(selfie),
        id_number=SecretStr(str(id_value)) if id_value else None,
        id_verified=gov.get("status") is True,
        widget_id=(str(entity["widget_id"]) if entity.get("widget_id") else None),
    )


class DojahStepUpClient:
    """Reads a step-up result through the KYC client's HTTP call and retry."""

    async def fetch_step_up(self, *, reference_id: str) -> StepUpCheckResult:
        # Built here, not in the dependency: a missing key fails the fetch
        # (503 STEP_UP_UNAVAILABLE), never the request setup (500), and
        # ``/start`` never needs it.
        from app.integrations.dojah.client import DojahClient  # noqa: PLC0415

        raw = await DojahClient().fetch_raw(reference_id=reference_id)
        return parse_step_up(raw)


# ── dev and test only ────────────────────────────────────────────────────────

# reference -> (BVN, marker). Filled at ``start`` in a fake environment only,
# so a local run can complete a check end to end without Dojah.
_REMEMBERED: dict[str, tuple[str, str]] = {}


def remember(reference_id: str, *, id_number: str | None, marker: str) -> None:
    _REMEMBERED[reference_id] = (id_number or "", marker)


class FakeStepUpProvider:
    """Deterministic by a marker in the user's email (dev captures only):
    ``stepup-face`` scores 40 (a different person), ``stepup-live`` fails
    liveness (a photo), ``stepup-pending`` is still running, ``stepup-down``
    is Dojah unavailable; anything else passes with the user's own BVN."""

    async def fetch_step_up(self, *, reference_id: str) -> StepUpCheckResult:
        id_number, marker = _REMEMBERED.get(reference_id, ("", ""))
        if "stepup-down" in marker:
            raise RuntimeError("fake Dojah unavailable")
        return StepUpCheckResult(
            reference_id=reference_id,
            status="pending" if "stepup-pending" in marker else "success",
            verification_type="bvn",
            liveness_passed="stepup-live" not in marker,
            match_score=40.0 if "stepup-face" in marker else 92.0,
            id_number=SecretStr(id_number) if id_number else None,
            id_verified=True,
        )


def using_fake_step_up() -> bool:
    from app.integrations.dojah.factory import _is_fake_env  # noqa: PLC0415

    return _is_fake_env()


def get_step_up_provider() -> StepUpProvider:
    if using_fake_step_up():
        return FakeStepUpProvider()
    return DojahStepUpClient()
