from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints

from app.schemas.auth import LoginResponse, PinLoginResponse

DeviceId = Annotated[
    str, StringConstraints(min_length=16, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
]
Nonce = Annotated[str, Field(min_length=1, max_length=128)]
Signature = Annotated[str, Field(min_length=1, max_length=256)]


class BiometricChallengeRequest(BaseModel):
    """Bearer-authenticated challenge. ``unlock`` has its own route."""

    purpose: Literal["enroll", "pay"]
    device_id: DeviceId


class BiometricUnlockChallengeRequest(BaseModel):
    device_id: DeviceId
    refresh_token: str = Field(min_length=1, max_length=4096)


class BiometricChallengeResponse(BaseModel):
    nonce: str
    expires_in: int = 60


class BiometricEnrollRequest(BaseModel):
    device_id: DeviceId
    public_key: str = Field(min_length=1, max_length=512)
    platform: Literal["ios", "android"]
    biometric_type: Literal["face_id", "touch_id", "fingerprint", "face"]
    pin: str = Field(pattern=r"^\d{4}$")
    nonce: Nonce
    signature: Signature


class BiometricUnlockRequest(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=4096)
    device_id: DeviceId
    nonce: Nonce
    signature: Signature


class BiometricVerifyRequest(BaseModel):
    device_id: DeviceId
    nonce: Nonce
    signature: Signature


class BiometricStatusResponse(BaseModel):
    enabled: bool
    key_id: str | None = None


class BiometricUnlockResponse(PinLoginResponse):
    key_id: str


class BiometricLoginChallengeRequest(BaseModel):
    key_id: UUID
    device_id: DeviceId


class BiometricLoginRequest(BaseModel):
    key_id: UUID
    device_id: DeviceId
    nonce: Nonce
    signature: Signature
    biometric_type: Literal["face_id", "touch_id", "fingerprint", "face"]


class BiometricLoginResponse(LoginResponse):
    # None when a verification gate routed the user elsewhere (no tokens issued).
    key_id: str | None = None


class BiometricNotMeRequest(BaseModel):
    token: str = Field(min_length=1, max_length=4096)
