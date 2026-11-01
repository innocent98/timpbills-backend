"""BillProvider Protocol — the single interface BillService and the
reconcile worker depend on. Every method returns typed schemas from
`schemas.py`; provider-specific error shapes are translated to
`ProviderTemporaryFailure` / `ProviderPermanentFailure` at the client
boundary."""
from decimal import Decimal
from typing import Protocol, runtime_checkable

from app.integrations.vtpass.schemas import (
    BillPurchaseResponse,
    CablePlanList,
    DataPlanList,
    IntlCountry,
    IntlOperator,
    IntlVariationList,
    JambValidation,
    MeterValidation,
    ServiceCatalog,
    SmartcardValidation,
)


@runtime_checkable
class BillProvider(Protocol):
    """Abstract bill-provider surface. Sprint 3 covers airtime + data;
    Sprint 4 extends the same Protocol with `validate_meter`,
    `purchase_electricity`, `validate_smartcard`, `list_cable_plans`, and
    `purchase_cable` on the existing VTPass implementation. (The earlier
    3-method preview has been split: smartcard validation and the cable
    catalog are their own calls, matching VTPass's endpoint shape.)

    All methods are async. `request_id` is our internal transaction
    reference (`TMP-YYMMDD-…`) — VTPass uses it as its idempotency key,
    and our reconcile worker passes it to `requery` to check status.
    """

    # ── Airtime ─────────────────────────────────────────────────────────

    async def purchase_airtime(
        self,
        *,
        request_id: str,
        service_id: str,
        phone: str,
        amount_ngn: Decimal,
    ) -> BillPurchaseResponse: ...

    # ── Data ────────────────────────────────────────────────────────────

    async def list_data_plans(self, *, service_id: str) -> DataPlanList: ...

    async def purchase_data(
        self,
        *,
        request_id: str,
        service_id: str,
        phone: str,
        variation_code: str,
        amount_ngn: Decimal,
    ) -> BillPurchaseResponse: ...

    # ── Electricity ─────────────────────────────────────────────────────

    async def validate_meter(
        self,
        *,
        request_id: str,
        service_id: str,
        meter_number: str,
        meter_type: str,
    ) -> MeterValidation: ...

    async def purchase_electricity(
        self,
        *,
        request_id: str,
        service_id: str,
        meter_number: str,
        meter_type: str,
        amount_ngn: Decimal,
        phone: str | None = None,
    ) -> BillPurchaseResponse:
        """Purchase electricity (prepaid token or postpaid payment).

        `phone` is optional at the Protocol level but carries a real
        upstream requirement: VTPass's `/api/pay` for electricity
        REQUIRES a `phone` field (used to dispatch the token SMS from
        their side; we suppress that notification channel in favour of
        our own, but the field must still be present on the wire).
        Callers (BillService) pass the authenticated user's phone when
        available. The real client falls back to an empty string when
        `None` — VTPass accepts empty and skips its SMS.
        (B3 addition beyond the B1 preview signature.)
        """
        ...

    # ── Cable TV ────────────────────────────────────────────────────────

    async def validate_smartcard(
        self,
        *,
        request_id: str,
        service_id: str,
        smartcard_number: str,
    ) -> SmartcardValidation: ...

    async def list_cable_plans(self, *, service_id: str) -> CablePlanList: ...

    async def purchase_cable(
        self,
        *,
        request_id: str,
        service_id: str,                 # bare slug e.g. "dstv" — no -change suffix
        smartcard_number: str,
        variation_code: str,
        amount_ngn: Decimal,
        subscription_type: str,          # "renew" | "change" — VTPass-canonical
        phone: str,                      # required by VTPass for SMS dispatch
        quantity: int = 1,               # months/units — VTPass defaults to 1
    ) -> BillPurchaseResponse: ...

    # ── Showmax (streaming voucher, no smartcard) ───────────────────────

    async def list_service_plans(self, *, service_id: str) -> CablePlanList:
        """Plan catalogue for a non-cable service (Showmax). Same shape as
        the cable catalogue; variations are de-duplicated by code."""
        ...

    async def purchase_showmax(
        self,
        *,
        request_id: str,
        phone: str,
        variation_code: str,
        amount_ngn: Decimal,
    ) -> BillPurchaseResponse:
        """Buy a Showmax plan. The voucher arrives in the response under
        ``Voucher`` and is persisted by ``BillService.apply_provider_result``."""
        ...

    # ── Education (WAEC checker / registration, JAMB) ───────────────────

    async def validate_jamb_profile(
        self,
        *,
        request_id: str,
        profile_id: str,
        variation_code: str,
    ) -> JambValidation:
        """Look up a JAMB profile. An empty ``Customer_Name`` is a failed
        validation (ProviderPermanentFailure)."""
        ...

    async def purchase_education(
        self,
        *,
        request_id: str,
        service_id: str,                 # "waec" | "waec-registration" | "jamb"
        variation_code: str,
        quantity: int,
        phone: str,
        amount_ngn: Decimal,             # the TOTAL (unit price x quantity)
        profile_id: str | None = None,   # JAMB only
    ) -> BillPurchaseResponse:
        """Buy exam PINs. They arrive in the response (``cards``, ``tokens``
        or ``Pin``) and are persisted by ``BillService.apply_provider_result``."""
        ...

    # ── International airtime catalog ───────────────────────────────────

    async def list_intl_countries(self) -> list[IntlCountry]:
        """Every destination VTPass can top up abroad (includes NG)."""
        ...

    async def list_intl_variations(self, *, operator_id: str) -> IntlVariationList:
        """Priced top-up products of one operator. Rows with no usable price
        are dropped, so the list can be empty."""
        ...

    async def purchase_intl_airtime(
        self,
        *,
        request_id: str,
        recipient: str,
        customer_phone: str,
        email: str,
        country_code: str,
        operator_id: str,
        variation_code: str,
        foreign_amount: Decimal,
        amount_ngn: Decimal,
    ) -> BillPurchaseResponse:
        """Buy top-up for a foreign number. ``amount_ngn`` is what the user
        paid; VTPass echoes ``foreign_amount`` back as the delivered amount."""
        ...

    async def list_intl_operators(self, *, country_code: str) -> list[IntlOperator]:
        """Operators for mobile top-up (``product_type_id=1``) in a country.
        Product types are checked first; a country without top-up returns an
        empty list rather than an error."""
        ...

    # ── Status requery (used by the reconcile worker) ───────────────────

    async def requery(self, *, request_id: str) -> BillPurchaseResponse: ...

    # ── Service catalog (Sprint 5 audit) ────────────────────────────────

    async def list_services(self, *, identifier: str) -> ServiceCatalog: ...


# ── Domain exceptions — raised by the real client, caught by BillService ──

class ProviderTemporaryFailure(Exception):
    """Transient error (network, 5xx, timeout) — BillService should leave
    the transaction PENDING and let the reconcile worker requery."""


class ProviderConnectFailure(ProviderTemporaryFailure):
    """No connection was opened, so VTPass cannot have seen the request. The
    only temporary failure where resending a purchase is safe."""


class ProviderPermanentFailure(Exception):
    """Non-retryable error (400 / 422 / invalid service / bad amount) —
    BillService should mark the transaction FAILED and refund any debit
    already taken from the wallet."""
