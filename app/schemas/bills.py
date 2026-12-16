"""Request/response schemas for /bills/*."""
import re
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

# Canonical NG network identifiers. Accepted both upper and lower cased;
# BillService normalizes via `.lower()` for VTPass service IDs.
Network = Literal[
    "MTN", "AIRTEL", "GLO", "GLO_SME", "ETISALAT", "9MOBILE",
    "mtn", "airtel", "glo", "glo-sme", "glo_sme", "etisalat", "9mobile",
]


# ── Airtime ─────────────────────────────────────────────────────────────


class AirtimePurchaseRequest(BaseModel):
    network: Network
    phone: str = Field(min_length=11, max_length=14)
    # Airtime amounts are whole naira; enforce server-side to avoid float
    # edges from VTPass.
    amount: Decimal = Field(gt=Decimal("0"))


class AirtimePurchaseResponse(BaseModel):
    reference: str
    status: str                      # "success" | "failed" | "processing"
    delivered_amount: Decimal
    requested_amount: Decimal
    partial: bool = False            # true when delivered < requested


# ── Data ────────────────────────────────────────────────────────────────


class DataPurchaseRequest(BaseModel):
    network: Network
    phone: str = Field(min_length=11, max_length=14)
    variation_code: str              # opaque VTPass id


class DataPurchaseResponse(BaseModel):
    reference: str
    status: str
    plan_name: str
    price: Decimal


class DataPlanView(BaseModel):
    variation_code: str
    name: str
    price: Decimal
    validity: str | None = None


class DataPlanListResponse(BaseModel):
    service_id: str
    plans: list[DataPlanView]


# ── Electricity ─────────────────────────────────────────────────────────


class MeterValidationRequest(BaseModel):
    service_id: str                       # DisCo slug, e.g. "ikeja-electric"
    # Real NG meter numbers are 11–13 digits; bound keeps fuzz payloads
    # out of the Redis cache key and the downstream VTPass call.
    meter_number: str = Field(min_length=1, max_length=20)
    meter_type: Literal["prepaid", "postpaid"]


class MeterValidationResponse(BaseModel):
    """Mirrors ``app.integrations.vtpass.schemas.MeterValidation`` — the
    API surface stays decoupled from the integration schema so an
    upstream shape change doesn't leak into the client contract."""
    service_id: str
    meter_number: str
    customer_name: str
    address: str
    meter_type: Literal["prepaid", "postpaid"]


class ElectricityPurchaseRequest(BaseModel):
    service_id: str = Field(min_length=1)             # DisCo slug, e.g. "ikeja-electric"
    meter_number: str = Field(min_length=1, max_length=20)
    meter_type: Literal["prepaid", "postpaid"]
    # Sprint 4 B26: `phone` was removed from the request body — the
    # VTPass wire still needs a contact number (DisCos use it for SMS-
    # resend of lost tokens), but that concern belongs to the backend
    # adapter, not the client. The endpoint now auto-injects `user.phone`
    # from the authenticated profile when calling BillService, so the
    # mobile UI doesn't ask the user to type the same number they
    # already verified at KYC-1. If VTPass ever requires a distinct
    # recipient phone for electricity (they don't today), that would
    # be a deliberate re-addition here.
    amount: Decimal = Field(gt=Decimal("0"))


class ElectricityPurchaseResponse(BaseModel):
    reference: str
    status: str                              # value of TransactionStatus
    service_id: str
    meter_number: str
    amount: Decimal
    # Populated from tx.meta["token"] / tx.meta["units"] on delivered
    # responses; None on failed or pending. A pending tx gets populated
    # by the reconcile worker if the upstream DisCo later lands it.
    token: str | None = None
    units: str | None = None


# ── Cable ────────────────────────────────────────────────────────────────


class CableProviderView(BaseModel):
    id: str                                  # "dstv" — VTPass serviceID
    name: str                                # "DSTV Subscription"
    image: str | None = None                 # absolute logo URL from VTPass
    minimum_amount: Decimal | None = None    # from VTPass catalog
    maximum_amount: Decimal | None = None


class CableProviderListResponse(BaseModel):
    providers: list[CableProviderView]
    # Voucher-only providers (ShowMax): no smartcard, so not in `providers`.
    # Sent so the app can show their logo.
    streaming: list[CableProviderView] = []


class SmartcardValidationRequest(BaseModel):
    service_id: str = Field(min_length=1)    # cable slug, e.g. "dstv"
    smartcard_number: str = Field(min_length=1, max_length=20)


class SmartcardValidationResponse(BaseModel):
    """Mirrors ``app.integrations.vtpass.schemas.SmartcardValidation``."""
    service_id: str
    smartcard_number: str
    customer_name: str
    current_plan_name: str                   # empty on fresh/inactive cards
    current_plan_code: str                   # empty on fresh/inactive cards
    status: str                              # "active" | "inactive" | …
    renewal_amount: Decimal                  # 0 on inactive cards


class CablePlanView(BaseModel):
    variation_code: str
    name: str
    price: Decimal
    validity: str | None = None
    # Showmax only: price + service_fee is what the user pays and what
    # expected_amount must equal.
    service_fee: Decimal | None = None
    total_amount: Decimal | None = None


class CablePlanListResponse(BaseModel):
    service_id: str
    plans: list[CablePlanView]


class CablePurchaseRequest(BaseModel):
    service_id: str = Field(min_length=1)              # "dstv" etc. — base slug (no -change suffix)
    smartcard_number: str = Field(min_length=1, max_length=20)
    mode: Literal["renew", "change"]
    # Required only for mode=change; BillService enforces. Optional at
    # the schema layer so a renew request can omit it cleanly.
    variation_code: str | None = None


class CablePurchaseResponse(BaseModel):
    reference: str
    status: str
    service_id: str
    smartcard_number: str
    mode: str                                          # "renew" | "change"
    plan_code: str
    plan_name: str
    amount: Decimal


# ── Showmax ─────────────────────────────────────────────────────────────


class ShowmaxPurchaseRequest(BaseModel):
    phone: str = Field(min_length=11, max_length=14)
    variation_code: str = Field(min_length=1)
    # The total the user saw: plan price plus service fee. A mismatch with
    # the server total is a 409 PRICE_CHANGED before any debit.
    expected_amount: Decimal = Field(gt=Decimal("0"))

    @field_validator("phone")
    @classmethod
    def _normalise_phone(cls, v: str) -> str:
        """VTPass takes the local 0XXXXXXXXXX form. Accept +234 / 234 input
        and reject anything that is not a Nigerian mobile shape."""
        p = v.strip()
        if p.startswith("+234"):
            p = "0" + p[4:]
        elif p.startswith("234") and len(p) == 13:
            p = "0" + p[3:]
        if not re.fullmatch(r"0\d{10}", p):
            raise ValueError("phone must be a Nigerian number like 08012345678")
        return p


class ShowmaxPurchaseResponse(BaseModel):
    """No voucher here: clients read it from GET /transactions/{ref}, and
    this body is stored in the idempotency cache."""
    reference: str
    status: str
    plan_name: str
    amount: Decimal
    fee: Decimal


# ── Education (WAEC, JAMB) ──────────────────────────────────────────────


class EducationProductView(BaseModel):
    service_id: str                  # "waec" | "waec-registration" | "jamb"
    variation_code: str
    name: str
    price: Decimal                   # unit price
    validity: str | None = None
    max_quantity: int                # server cap for this service


class EducationProductListResponse(BaseModel):
    exam: str
    products: list[EducationProductView]
    # Services of this exam whose catalogue failed (e.g. "waec-registration").
    unavailable_services: list[str] = []


class JambValidationRequest(BaseModel):
    # JAMB profile codes are exactly 10 digits; the pattern keeps odd input
    # out of the cache key and the VTPass call.
    profile_id: str = Field(pattern=r"^\d{10}$")
    variation_code: str = Field(min_length=1, max_length=64)


class JambValidationResponse(BaseModel):
    profile_id: str
    variation_code: str
    customer_name: str


class EducationPurchaseRequest(BaseModel):
    # A plain str, not a Literal: an unknown id is a 400 from the route
    # (it picks the availability flag from this value), not a 422.
    service_id: str = Field(min_length=1, max_length=40)
    variation_code: str = Field(min_length=1, max_length=64)
    # Overall 1 to 5; the per-service cap (waec 5, waec-registration 1,
    # jamb 1) is enforced below and again in BillService.
    quantity: int = Field(ge=1, le=5)
    profile_id: str | None = Field(default=None, pattern=r"^\d{10}$")
    # The TOTAL the user saw (unit price x quantity). A mismatch with the
    # server total is a 409 PRICE_CHANGED before any debit.
    expected_amount: Decimal = Field(gt=Decimal("0"))

    @model_validator(mode="after")
    def _jamb_rules(self) -> "EducationPurchaseRequest":
        if self.service_id in ("jamb", "waec-registration") and self.quantity != 1:
            raise ValueError("This service is one PIN per purchase")
        if self.service_id == "jamb":
            if not self.profile_id:
                raise ValueError("profile_id is required for JAMB")
        return self


class EducationPurchaseResponse(BaseModel):
    """No PINs here: clients read them from GET /transactions/{ref}, and
    this body is stored in the idempotency cache."""
    reference: str
    status: str
    amount: Decimal
    quantity: int


# ── Networks catalog (for GET /bills/airtime/networks) ─────────────────


class NetworkView(BaseModel):
    id: str                          # "mtn" — VTPass serviceID
    name: str                        # display name from VTPass catalog
    prefixes: list[str]              # ["0803", "0806", ...] — UX-side autodetect
    image: str | None = None         # absolute logo URL from VTPass
    minimum_amount: Decimal | None = None  # from VTPass catalog
    maximum_amount: Decimal | None = None


class NetworkListResponse(BaseModel):
    networks: list[NetworkView]


# ── Electricity DisCo catalog (Sprint 5 audit) ─────────────────────────
# Replaces the hardcoded mobile + backend DisCo lists with a live
# pass-through of VTPass's /api/services?identifier=electricity-bill.
# Our prior static lists had drifted slugs (`phed` → live is
# `portharcourt-electric`; `yedc` → `yola-electric`) that caused
# "product does not exist" failures at purchase time.


class DiscoView(BaseModel):
    id: str                          # VTPass serviceID, e.g. "ikeja-electric"
    name: str                        # "Ikeja Electric Payment - IKEDC"
    image: str | None = None         # absolute logo URL
    minimum_amount: Decimal | None = None
    maximum_amount: Decimal | None = None


class DiscoListResponse(BaseModel):
    discos: list[DiscoView]


class ServiceAvailabilityResponse(BaseModel):
    enabled: list[str]


# ── International airtime catalog ───────────────────────────────────────


class IntlCountryView(BaseModel):
    code: str
    name: str
    currency: str
    dial_prefix: str
    flag_url: str


class IntlCountryListResponse(BaseModel):
    countries: list[IntlCountryView]


class IntlOperatorView(BaseModel):
    operator_id: str
    name: str
    image_url: str


class IntlOperatorListResponse(BaseModel):
    country_code: str
    operators: list[IntlOperatorView]


class IntlVariationView(BaseModel):
    variation_code: str
    name: str
    fixed_price: bool
    foreign_amount: Decimal | None = None     # fixed rows only
    min_amount: Decimal | None = None         # flexible rows only
    max_amount: Decimal | None = None         # flexible rows only
    rate: Decimal | None = None               # NGN per foreign unit, flexible rows
    charged_amount: Decimal | None = None     # NGN, fixed rows


class IntlVariationListResponse(BaseModel):
    operator_id: str
    currency: str
    variations: list[IntlVariationView]


class IntlAirtimePurchaseRequest(BaseModel):
    country_code: str = Field(pattern=r"^[A-Z]{2}$")
    operator_id: str = Field(pattern=r"^\d{1,12}$")
    variation_code: str = Field(min_length=1, max_length=64)
    phone: str = Field(min_length=6, max_length=20)
    # In the destination currency. Required on flexible variations; a fixed
    # variation sets its own and this is ignored.
    amount: Decimal | None = Field(default=None, gt=Decimal("0"), max_digits=12, decimal_places=2)
    # The naira charge the user saw. A mismatch with the server charge is a
    # 409 PRICE_CHANGED before any debit.
    expected_amount: Decimal = Field(gt=Decimal("0"))

    @field_validator("phone")
    @classmethod
    def _normalise_phone(cls, v: str) -> str:
        """Digits only, no plus. Length only: numbering differs per country,
        and the sandbox test numbers are Nigerian in shape."""
        p = re.sub(r"[\s-]", "", v).removeprefix("+")
        if not re.fullmatch(r"\d{6,15}", p):
            raise ValueError("phone must be 6 to 15 digits")
        return p


class IntlAirtimePurchaseResponse(BaseModel):
    reference: str
    status: str
    amount: Decimal                  # NGN debited
    foreign_amount: Decimal
    currency: str
