"""KYC request/response schemas (A7) — the frozen HTTP contract mobile
integrates against. Field names and shapes here must match the spec
exactly; see app/api/v1/endpoints/kyc.py for the mapping from KycRecord.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.anchor_account import AddressIn


class KycConfigResponse(BaseModel):
    app_id: str | None
    public_key: str | None
    bvn_widget_id: str | None
    nin_widget_id: str | None
    environment: str
    anchor_enabled: bool


class KycStartRequest(BaseModel):
    # The BVN/NIN is PII: keep it out of validation error bodies and logs.
    model_config = ConfigDict(hide_input_in_errors=True)

    # Not a Literal: an unrecognized value must reach KycService (which
    # raises ValueError) so the endpoint can map it to the spec's
    # `INVALID_VERIFICATION_TYPE` error code, rather than surfacing
    # FastAPI's generic VALIDATION_ERROR envelope.
    verification_type: str
    date_of_birth: date | None = None
    # Required for bvn when Anchor is enabled; enforced in KycService so the
    # error carries the `profile_incomplete` code and the missing fields.
    id_number: str | None = Field(default=None, pattern=r"^\d{11}$")
    gender: Literal["male", "female"] | None = None
    address: AddressIn | None = None


class KycStartResponse(BaseModel):
    reference_id: str


class KycConfirmRequest(BaseModel):
    reference_id: str


class KycVerifyResponse(BaseModel):
    status: str
    tier: int
    verification_type: str
    reference: str
    liveness_passed: bool
    face_match: bool
    failure_reason: str | None = None


class KycStatusRecord(BaseModel):
    verification_type: str
    status: str
    reference: str
    liveness_passed: bool
    face_match: bool
    created_at: datetime
    failure_reason: str | None = None


class KycStatusResponse(BaseModel):
    tier: int
    records: list[KycStatusRecord]
