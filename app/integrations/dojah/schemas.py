from datetime import date
from typing import Literal

from pydantic import BaseModel, SecretStr


class KycVerificationResult(BaseModel):
    verification_type: Literal["bvn", "nin"]
    status: Literal["success", "pending", "failed"]
    id_verified: bool
    liveness_passed: bool
    face_match: bool
    face_match_confidence: int
    masked_id: str
    provider_reference: str
    identity_name: str | None = None
    identity_dob: date | None = None
    failure_reason: str | None = None
    # Full government ID from the gov record. SecretStr so it never appears in
    # repr/logs; only the KYC service reads it, for the cross-check.
    id_number: SecretStr | None = None
    # BVN-record identity, used for Anchor's tier 2 check.
    identity_phone: str | None = None
    identity_gender: str | None = None
    identity_first_name: str | None = None
    identity_last_name: str | None = None
    identity_middle_name: str | None = None
