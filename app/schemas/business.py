"""Request bodies for the business onboarding API (business plan 4.4, Task B3).

BVN, NIN and ID numbers are write only: they appear here and nowhere in a
response. ``repr`` hides them (``Field(repr=False)``) and the 422 handler
drops the echoed input for ``bvn`` and ``id_number``.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.db.models._enums import BusinessVolumeBand, OfficerIdType
from app.integrations.anchor.business_schemas import to_anchor_phone

_DIGITS_11 = r"^\d{11}$"

# The titles Anchor accepts for an officer (its sandbox refuses any other
# value). The app shows these as a picker: ``officer_titles`` in the business view.
OFFICER_TITLES = (
    "CEO",
    "COO",
    "CFO",
    "President",
    "CIO",
    "VP",
    "Treasurer",
    "Controller",
    "Manager",
    "Partner",
    "Member",
)
OfficerTitle = Literal[
    "CEO",
    "COO",
    "CFO",
    "President",
    "CIO",
    "VP",
    "Treasurer",
    "Controller",
    "Manager",
    "Partner",
    "Member",
]


def _local_phone(value: str | None) -> str | None:
    """An officer phone is stored the way Anchor needs it: 11 digits, local."""
    if value is None:
        return None
    local = to_anchor_phone(value)
    if len(local) != 11 or not local.isdigit():
        raise ValueError("Enter an 11 digit phone number, for example 08012345678.")
    return local


class AddressIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address_line1: str = Field(min_length=3, max_length=120)
    address_line2: str | None = Field(default=None, max_length=120)
    city: str = Field(min_length=2, max_length=60)
    state: str = Field(min_length=2, max_length=60)
    postal_code: str | None = Field(default=None, max_length=12)
    country: str = Field(default="NG", pattern=r"^[A-Z]{2}$")


class _BusinessFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    legal_name: str = Field(min_length=2, max_length=200)
    trading_name: str | None = Field(default=None, max_length=200)
    registration_type: str
    registration_number: str = Field(pattern=r"^[A-Za-z]{0,2}\d{1,10}$")
    date_of_registration: date
    industry: str = Field(max_length=64)
    description: str = Field(min_length=10, max_length=500)
    website: str | None = Field(default=None, max_length=255)
    email_general: EmailStr
    email_support: EmailStr
    email_dispute: EmailStr
    phone: str = Field(pattern=r"^\+?\d{10,14}$")
    registered_address: AddressIn
    operating_address: AddressIn
    expected_monthly_volume: BusinessVolumeBand

    @field_validator("date_of_registration")
    @classmethod
    def _not_future(cls, value: date) -> date:
        if value > date.today():
            raise ValueError("date of registration cannot be in the future")
        return value


class BusinessCreate(_BusinessFields):
    pass


class BusinessUpdate(BaseModel):
    """Every field optional; only those sent change."""

    model_config = ConfigDict(extra="forbid")

    legal_name: str | None = Field(default=None, min_length=2, max_length=200)
    trading_name: str | None = Field(default=None, max_length=200)
    registration_type: str | None = None
    registration_number: str | None = Field(default=None, pattern=r"^[A-Za-z]{0,2}\d{1,10}$")
    date_of_registration: date | None = None
    industry: str | None = Field(default=None, max_length=64)
    description: str | None = Field(default=None, min_length=10, max_length=500)
    website: str | None = Field(default=None, max_length=255)
    email_general: EmailStr | None = None
    email_support: EmailStr | None = None
    email_dispute: EmailStr | None = None
    phone: str | None = Field(default=None, pattern=r"^\+?\d{10,14}$")
    registered_address: AddressIn | None = None
    operating_address: AddressIn | None = None
    expected_monthly_volume: BusinessVolumeBand | None = None

    @field_validator("date_of_registration")
    @classmethod
    def _not_future(cls, value: date | None) -> date | None:
        if value is not None and value > date.today():
            raise ValueError("date of registration cannot be in the future")
        return value


class OfficerCreate(BaseModel):
    """A director or owner. ``is_self`` marks the signed in owner: their names
    and date of birth come from their verified record and anything sent for
    them is ignored. An officer whose BVN is the owner's is treated as the
    owner whether or not ``is_self`` is sent."""

    model_config = ConfigDict(extra="forbid")

    is_self: bool = False
    is_director: bool = False
    is_owner: bool = False
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    middle_name: str | None = Field(default=None, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    maiden_name: str | None = Field(default=None, max_length=100)
    date_of_birth: date | None = None
    nationality: str = Field(default="NG", pattern=r"^[A-Z]{2}$")
    title: OfficerTitle | None = None
    email: EmailStr | None = None
    phone: str | None = Field(default=None, pattern=r"^\+?\d{10,14}$")
    address: AddressIn | None = None

    @field_validator("phone")
    @classmethod
    def _phone_local(cls, v: str | None) -> str | None:
        return _local_phone(v)

    bvn: str = Field(pattern=_DIGITS_11, repr=False)
    id_type: OfficerIdType
    id_number: str = Field(min_length=5, max_length=20, pattern=r"^[A-Za-z0-9]+$", repr=False)
    nin: str | None = Field(default=None, pattern=_DIGITS_11, repr=False)
    percentage_owned: Decimal | None = Field(default=None, gt=0, le=100, decimal_places=2)


class OfficerUpdate(BaseModel):
    """Only these may change. Names, date of birth and BVN are fixed once
    added (remove and add the officer again); for the owner they are always
    their verified details."""

    model_config = ConfigDict(extra="forbid")

    is_director: bool | None = None
    is_owner: bool | None = None
    title: OfficerTitle | None = None
    email: EmailStr | None = None
    phone: str | None = Field(default=None, pattern=r"^\+?\d{10,14}$")
    address: AddressIn | None = None

    @field_validator("phone")
    @classmethod
    def _phone_local(cls, v: str | None) -> str | None:
        return _local_phone(v)

    nationality: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    id_type: OfficerIdType | None = None
    id_number: str | None = Field(
        default=None, min_length=5, max_length=20, pattern=r"^[A-Za-z0-9]+$", repr=False
    )
    nin: str | None = Field(default=None, pattern=_DIGITS_11, repr=False)
    percentage_owned: Decimal | None = Field(default=None, gt=0, le=100, decimal_places=2)
