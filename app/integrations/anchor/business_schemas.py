"""Shapes for Anchor's business customer API (business plan 4.5, Task B2).

Read from Anchor's business customer pages on 2026-12-10 (creation, KYB,
manage, deposit account). Where the docs disagree with themselves the parsers
accept every spelling they show:

* industry: underscore values in the enum, hyphen in the examples;
* officer share: ``percentageOwned`` in requests, ``percentOwned`` in answers;
* business details: ``basicDetail`` in the create body, ``detail`` in answers;
* an officer's id: ``officerId`` in the create answer, ``data.id`` when added.

Only ``verification.status: "unverified"`` is documented for a business; every
other status is normalised by ``normalize_kyb_status`` from the event names
(``awaitingDocument``, ``manualReview``, ``reenter_information`` ...) and is
**not verified against Anchor** until question K6 is answered.

Plain identity numbers (officer BVN, ID number) exist on ``OfficerInput`` in
memory only, for the one request that sends them. Nothing here is logged, and
``__repr__`` of the inputs hides them.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

# ── industry: our spelling ⇄ Anchor's enum ────────────────────────────────

# Anchor's 75 values, copied from the "Registration Types and Industry" list.
ANCHOR_INDUSTRIES: tuple[str, ...] = (
    "Agriculture_AgriculturalCooperatives",
    "Agriculture_AgriculturalServices",
    "Commerce_Automobiles",
    "Commerce_DigitalGoods",
    "Commerce_PhysicalGoods",
    "Commerce_RealEstate",
    "Commerce_DigitalServices",
    "Commerce_LegalServices",
    "Commerce_PhysicalServices",
    "Commerce_ProfessionalServices",
    "Commerce_OtherProfessionalServices",
    "Education_NurserySchools",
    "Education_PrimarySchools",
    "Education_SecondarySchools",
    "Education_TertiaryInstitutions",
    "Education_VocationalTraining",
    "Education_VirtualLearning",
    "Education_OtherEducationalServices",
    "Gaming_Betting",
    "Gaming_Lotteries",
    "Gaming_PredictionServices",
    "FinancialServices_FinancialCooperatives",
    "FinancialServices_CorporateServices",
    "FinancialServices_PaymentSolutionServiceProviders",
    "FinancialServices_Insurance",
    "FinancialServices_Investments",
    "FinancialServices_AgriculturalInvestments",
    "FinancialServices_Lending",
    "FinancialServices_BillPayments",
    "FinancialServices_Payroll",
    "FinancialServices_Remittances",
    "FinancialServices_Savings",
    "FinancialServices_MobileWallets",
    "Health_Gyms",
    "Health_Hospitals",
    "Health_Pharmacies",
    "Health_HerbalMedicine",
    "Health_Telemedicine",
    "Health_MedicalLaboratories",
    "Hospitality_Hotels",
    "Hospitality_Restaurants",
    "Nonprofits_ProfessionalAssociations",
    "Nonprofits_GovernmentAgencies",
    "Nonprofits_NGOs",
    "Nonprofits_PoliticalParties",
    "Nonprofits_ReligiousOrganizations",
    "Nonprofits_Leisure_Entertainment",
    "Nonprofits_Cinemas",
    "Nonprofits_Nightclubs",
    "Nonprofits_Events",
    "Nonprofits_Press_Media",
    "Nonprofits_RecreationCentres",
    "Nonprofits_StreamingServices",
    "Logistics_CourierServices",
    "Logistics_FreightServices",
    "Travel_Airlines",
    "Travel_Ridesharing",
    "Travel_TourServices",
    "Travel_Transportation",
    "Travel_TravelAgencies",
    "Utilities_CableTelevision",
    "Utilities_Electricity",
    "Utilities_Garbage_Disposal",
    "Utilities_Internet",
    "Utilities_Telecoms",
    "Utilities_Water",
    "Retail",
    "Wholesale",
    "Restaurants",
    "Construction",
    "Unions",
    "RealEstate",
    "FreelanceProfessional",
    "OtherProfessionalServices",
    "OtherEducationServices",
)

_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


_KEY_OVERRIDES = {"nonprofits_ng_os": "nonprofits_ngos"}  # an acronym the split mangles


def our_industry_key(anchor_value: str) -> str:
    """``Commerce_PhysicalGoods`` → ``commerce_physical_goods``; hyphens accepted."""
    parts = re.split(r"[_\-]", anchor_value.strip())
    key = "_".join(_CAMEL.sub("_", p).lower() for p in parts if p)
    return _KEY_OVERRIDES.get(key, key)


# Our key → Anchor's value. Our keys are what the app sends and we store.
INDUSTRIES: dict[str, str] = {our_industry_key(v): v for v in ANCHOR_INDUSTRIES}


def to_anchor_industry(our_key: str) -> str:
    try:
        return INDUSTRIES[our_key]
    except KeyError:
        raise ValueError("unknown industry") from None


def to_anchor_phone(value: str) -> str:
    """Anchor's sandbox wants an 11 digit local number ("phoneNumber size must
    be between 11 and 11", staging B10). We accept ``+2348012345678``, so turn
    the country code form into the local ``08012345678``. Any other shape goes
    through untouched and Anchor says what it thinks."""
    digits = "".join(c for c in value if c.isdigit())
    if digits.startswith("234") and len(digits) == 13:
        return "0" + digits[3:]
    return digits or value


def from_anchor_industry(value: str) -> str | None:
    """Anchor's answer (either spelling) back to our key; None when unknown."""
    key = our_industry_key(value)
    return key if key in INDUSTRIES else None


# ── KYB status ────────────────────────────────────────────────────────────

KybStatus = Literal[
    "unverified",
    "pending",
    "awaiting_documents",
    "manual_review",
    "approved",
    "rejected",
    "reenter_information",
    "error",
    "unknown",
]

_KYB_ALIASES: dict[str, KybStatus] = {
    "unverified": "unverified",
    "pending": "pending",
    "inprogress": "pending",
    "submitted": "pending",
    "awaitingdocument": "awaiting_documents",
    "awaitingdocuments": "awaiting_documents",
    "manualreview": "manual_review",
    "approved": "approved",
    "verified": "approved",
    "completed": "approved",
    "rejected": "rejected",
    "failed": "rejected",
    "reenterinformation": "reenter_information",
    "error": "error",
}


def normalize_kyb_status(raw: object) -> KybStatus:
    """Any casing or separator of a status or event suffix; ``unknown`` otherwise."""
    if not isinstance(raw, str):
        return "unknown"
    key = re.sub(r"[^a-z]", "", raw.lower().rsplit(".", 1)[-1])
    return _KYB_ALIASES.get(key, "unknown")


# ── inputs ─────────────────────────────────────────────────────────────────


class Address(BaseModel):
    address_line1: str
    address_line2: str | None = None
    city: str
    state: str
    postal_code: str | None = None
    country: str = "NG"

    def to_anchor(self) -> dict[str, str]:
        out = {
            "addressLine_1": self.address_line1,
            "city": self.city,
            "state": self.state,
            "country": self.country,
        }
        if self.address_line2:
            out["addressLine_2"] = self.address_line2
        if self.postal_code:
            out["postalCode"] = self.postal_code
        return out


OfficerRole = Literal["DIRECTOR", "OWNER"]
AnchorIdType = Literal["DRIVERS_LICENSE", "VOTERS_CARD", "PASSPORT", "NATIONAL_ID", "NIN_SLIP"]


class OfficerInput(BaseModel):
    """One officer for one request. ``bvn`` and ``id_number`` are plain text in
    memory only; ``__repr__`` hides them."""

    ref: str  # our business_officers.id, never sent to Anchor
    role: OfficerRole
    first_name: str
    last_name: str
    middle_name: str | None = None
    maiden_name: str | None = None
    nationality: str
    date_of_birth: date
    email: str | None = None
    phone: str | None = None
    title: str | None = None
    address: Address | None = None
    bvn: str = Field(repr=False)
    id_type: AnchorIdType
    id_number: str = Field(repr=False)
    percentage_owned: Decimal | None = None

    def to_anchor(self) -> dict[str, object]:
        full_name: dict[str, str] = {"firstName": self.first_name, "lastName": self.last_name}
        if self.middle_name:
            full_name["middleName"] = self.middle_name
        if self.maiden_name:
            full_name["maidenName"] = self.maiden_name
        out: dict[str, object] = {
            "role": self.role,
            "fullName": full_name,
            "nationality": self.nationality,
            "dateOfBirth": self.date_of_birth.isoformat(),
            "bvn": self.bvn,
            "identificationType": self.id_type,
            "idDocumentNumber": self.id_number,
        }
        for key, value in (
            ("email", self.email),
            ("phoneNumber", to_anchor_phone(self.phone) if self.phone else None),
            ("title", self.title),
        ):
            if value:
                out[key] = value
        if self.address is not None:
            out["address"] = self.address.to_anchor()
        # Docs: "applies only to OWNER" (an example sends 0 for a director).
        # The sandbox refuses a director without it ("percentageOwned must not
        # be null", staging B10), so a director sends 0.
        if self.role == "OWNER" and self.percentage_owned is not None:
            out["percentageOwned"] = float(self.percentage_owned)
        elif self.role == "DIRECTOR":
            out["percentageOwned"] = 0
        return out


RegistrationType = Literal[
    "Private_Incorporated",
    "Incorporated_Trustees",
    "Business_Name",
    "Free_Zone",
    "Gov",
    "Private_Incorporated_Gov",
    "Cooperative_Society",
    "Public_Incorporated",
]


class BusinessInput(BaseModel):
    ref: str  # our businesses.id, sent as metadata
    business_name: str
    registration_type: RegistrationType
    date_of_registration: date
    industry: str  # OUR key; mapped at the edge
    description: str
    website: str | None = None
    email_general: str
    email_support: str
    email_dispute: str
    phone: str
    main_address: Address
    registered_address: Address
    officers: list[OfficerInput]
    # Question K2: Anchor's docs do not say what businessBvn is. Its sandbox
    # refuses a Business_Name customer without it (staging B10); the service
    # sends the proprietor's BVN. Sent only when the caller sets it.
    business_bvn: str | None = Field(default=None, repr=False)


# ── answers ────────────────────────────────────────────────────────────────


class AnchorOfficer(BaseModel):
    id: str
    role: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    percent_owned: Decimal | None = None
    verification_status: str | None = None


class BusinessCustomer(BaseModel):
    id: str
    kyb_status: KybStatus
    raw_status: str | None = None
    customer_status: str | None = None
    industry: str | None = None  # our key, when recognised
    officers: list[AnchorOfficer] = []
    required_documents: list[RequiredDocument] = []
    # Anchor's own explanation, digits redacted; never shown to a customer.
    detail: str | None = None


class RequiredDocument(BaseModel):
    """A document type Anchor wants. The pre-onboarding list has no usable id
    (every id is "0"); a customer's own documents carry real ids."""

    type: str
    description: str | None = None


class CustomerDocument(BaseModel):
    id: str
    document_type: str
    format: str | None = None  # "TEXT" | "FILE"
    submitted: bool = False
    verified: bool = False


class KybStarted(BaseModel):
    message: str | None = None


BusinessCustomer.model_rebuild()


class BusinessDepositAccount(BaseModel):
    """A business CURRENT account. Anchor answers with a masked number
    (``******7470``); the full number arrives later by ``accountNumber.created``."""

    id: str
    account_name: str
    status: str
    account_type: str | None = None
    account_number_masked: str | None = None
