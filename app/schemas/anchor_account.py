from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator

NIGERIAN_STATES: tuple[str, ...] = (
    "Abia", "Adamawa", "Akwa Ibom", "Anambra", "Bauchi", "Bayelsa", "Benue",
    "Borno", "Cross River", "Delta", "Ebonyi", "Edo", "Ekiti", "Enugu", "Gombe",
    "Imo", "Jigawa", "Kaduna", "Kano", "Katsina", "Kebbi", "Kogi", "Kwara",
    "Lagos", "Nasarawa", "Niger", "Ogun", "Ondo", "Osun", "Oyo", "Plateau",
    "Rivers", "Sokoto", "Taraba", "Yobe", "Zamfara", "FCT",
)  # fmt: skip

_STATE_BY_LOWER = {s.lower(): s for s in NIGERIAN_STATES}
_STATE_BY_LOWER["abuja"] = "FCT"
_STATE_BY_LOWER["federal capital territory"] = "FCT"


def normalize_state(value: str) -> str | None:
    """Canonical state name for `value` (case-insensitive), or None."""
    return _STATE_BY_LOWER.get(value.strip().lower())


class AddressIn(BaseModel):
    line1: Annotated[str, Field(min_length=3, max_length=120)]
    city: Annotated[str, Field(min_length=2, max_length=60)]
    state: str
    postal_code: Annotated[str | None, Field(pattern=r"^\d{6}$")] = None

    @field_validator("state")
    @classmethod
    def _canonical_state(cls, v: str) -> str:
        canonical = normalize_state(v)
        if canonical is None:
            raise ValueError("state must be one of the 36 Nigerian states or FCT")
        return canonical


class BankPhoneStartRequest(BaseModel):
    phone: str | None = Field(default=None, max_length=20)


class BankPhoneConfirmRequest(BaseModel):
    code: Annotated[str, Field(pattern=r"^\d{6}$")]


class BankActivateRequest(BaseModel):
    bvn: Annotated[str, Field(pattern=r"^\d{11}$", repr=False)]
    gender: Literal["male", "female"] | None = None
    address: AddressIn | None = None
