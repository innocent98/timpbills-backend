"""In-memory fake Dojah KYC provider — deterministic by `reference_id`
substring. TEST-ONLY: never wired into the real DI/factory. The real Dojah
client (calling api.dojah.io) ships in A3.

Unrecognized reference prefixes (e.g. a real backend-minted
`KYC-BVN-<token>`) default to a **success** result rather than raising —
this lets `KycService.start_verification`'s minted references round-trip
through `confirm_verification` end-to-end in tests without needing a
dedicated `PASS*` prefix. The explicit `FAILFACE*` / `FAILLIVE*` /
`PENDING*` markers still short-circuit to their deterministic outcomes."""
from typing import Literal

from pydantic import SecretStr

from app.integrations.dojah.schemas import KycVerificationResult


def _verification_type(reference_id: str) -> Literal["bvn", "nin"]:
    return "nin" if "NIN" in reference_id else "bvn"


def _masked_id(reference_id: str) -> str:
    """Last-2-digits style, e.g. '•••••••••17' — never the raw ID."""
    digits = "".join(ch for ch in reference_id if ch.isdigit())
    last_two = digits[-2:].rjust(2, "0")
    return f"{'•' * 9}{last_two}"


# Dev only: the ID the app started each reference with, so a fake verification
# echoes it the way Dojah's government record would (lets the KYC service's
# ID cross-check pass with the flag on). Never populated outside fake envs.
_REMEMBERED_IDS: dict[str, str] = {}


def remember_id(reference_id: str, id_number: str) -> None:
    _REMEMBERED_IDS[reference_id] = id_number


class FakeKycProvider:
    async def fetch_verification(self, *, reference_id: str) -> KycVerificationResult:
        result = await self._fetch(reference_id=reference_id)
        remembered = _REMEMBERED_IDS.get(reference_id)
        if remembered and result.status != "pending":
            result.id_number = SecretStr(remembered)
            result.masked_id = f"{'•' * 9}{remembered[-2:]}"
        return result

    async def _fetch(self, *, reference_id: str) -> KycVerificationResult:
        verification_type = _verification_type(reference_id)
        masked_id = _masked_id(reference_id)

        if "FAILFACE" in reference_id:
            return KycVerificationResult(
                verification_type=verification_type,
                status="failed",
                id_verified=True,
                liveness_passed=True,
                face_match=False,
                face_match_confidence=40,
                masked_id=masked_id,
                provider_reference=reference_id,
                failure_reason="face_mismatch",
            )
        if "FAILLIVE" in reference_id:
            return KycVerificationResult(
                verification_type=verification_type,
                status="failed",
                id_verified=True,
                liveness_passed=False,
                face_match=True,
                face_match_confidence=95,
                masked_id=masked_id,
                provider_reference=reference_id,
                failure_reason="liveness_failed",
            )
        if "PENDING" in reference_id:
            return KycVerificationResult(
                verification_type=verification_type,
                status="pending",
                id_verified=False,
                liveness_passed=False,
                face_match=False,
                face_match_confidence=0,
                masked_id=masked_id,
                provider_reference=reference_id,
                failure_reason=None,
            )
        # Default (includes explicit "PASS*" refs and any unrecognized —
        # e.g. real backend-minted — reference): success, all-true.
        return KycVerificationResult(
            verification_type=verification_type,
            status="success",
            id_verified=True,
            liveness_passed=True,
            face_match=True,
            face_match_confidence=95,
            masked_id=masked_id,
            provider_reference=reference_id,
            failure_reason=None,
        )
