"""In-memory FakeVTPassClient — deterministic, stateful for the lifetime
of a singleton. Test hooks mirror the Paystack fake's `will_succeed` /
`will_fail` convention. Seeds a default plan catalog so most tests don't
need to stub plans manually.

Sprint 3 usage: the factory returns this in dev/test environments; real
VTPass is only hit when VTPASS_SECRET_KEY is set AND the env is not in
the fake allowlist (matching Paystack's S2C-6 pattern).

Sprint 4 extension: electricity + cable. Same `_execute` pattern —
`purchase_electricity` / `purchase_cable` both reuse `_build_response` so
all four outcomes (success/partial/pending/failed) pick up consistently.
`validate_meter` / `validate_smartcard` raise `ProviderPermanentFailure`
when the matching `will_reject_*` hook is set; no new exception type —
the validation vs purchase distinction is carried by the method return
type, not the exception."""
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from app.integrations.vtpass.base import BillProvider, ProviderPermanentFailure
from app.integrations.vtpass.schemas import (
    BillDeliveryStatus,
    BillPurchaseResponse,
    CablePlanList,
    CablePlanVariation,
    DataPlanList,
    DataPlanVariation,
    IntlCountry,
    IntlOperator,
    IntlVariation,
    IntlVariationList,
    JambValidation,
    MeterValidation,
    ServiceCatalog,
    ServiceCatalogEntry,
    SmartcardValidation,
)

_Outcome = Literal["success", "failed", "pending", "partial"]


def _flag(code: str) -> str:
    return f"https://sandbox.vtpass.com/resources/flags/{code.lower()}.png"


_FAKE_INTL_COUNTRIES: list[IntlCountry] = [
    IntlCountry(code=c, name=n, currency=cur, dial_prefix=p, flag_url=_flag(c))
    for c, n, cur, p in [
        ("NG", "Nigeria", "NGN", "+234"),
        ("GH", "Ghana", "GHS", "+233"),
        ("GB", "United Kingdom", "GBP", "+44"),
        ("KE", "Kenya", "KES", "+254"),
        ("US", "United States", "USD", "+1"),
    ]
]

# GB is deliberately absent: a country VTPass lists but offers no top-up for.
# Shapes follow the live rows; operator 278 stands for one with no variations.
_FAKE_INTL_VARIATIONS: dict[str, IntlVariationList] = {
    "5": IntlVariationList(
        operator_id="5",
        currency="GHS",
        variations=[
            IntlVariation(
                variation_code="5", name="Enter flexible amount", fixed=False,
                min_amount=Decimal("1.00"), max_amount=Decimal("500.00"),
                rate=Decimal("132.23"),
            ),
            IntlVariation(
                variation_code="18263", name="2.50GHS IDD Bundle (30.4Mins)", fixed=True,
                foreign_amount=Decimal("2.50"), charged_amount_ngn=Decimal("330.56"),
            ),
        ],
    ),
}

_FAKE_INTL_OPERATORS: dict[str, list[IntlOperator]] = {
    "GH": [
        IntlOperator(operator_id="5", name="Ghana MTN",
                     image_url="https://sandbox.vtpass.com/resources/operators/5.png"),
        IntlOperator(operator_id="537", name="Ghana AirtelTigo",
                     image_url="https://sandbox.vtpass.com/resources/operators/537.png"),
        IntlOperator(operator_id="278", name="Ghana Telecel (Vodafone)",
                     image_url="https://sandbox.vtpass.com/resources/operators/278.png"),
    ],
}


@dataclass
class FakeVTPassClient(BillProvider):
    # request_id → outcome. Default outcome for unseeded refs is "success"
    # so the happy-path test for a feature doesn't need setup noise.
    _outcomes: dict[str, _Outcome] = field(default_factory=dict)

    # request_id → (delivered_ngn override) — only meaningful for "partial"
    # outcomes. If absent on a partial outcome, delivered = requested - 5.
    _partial_delivered: dict[str, Decimal] = field(default_factory=dict)

    # Mirrors VTPass: our request_id → its internal id. Populated on every
    # successful purchase so requery returns stable ids across calls.
    _transaction_ids: dict[str, str] = field(default_factory=dict)

    # What was requested — needed so requery returns the right amount on
    # subsequent lookups.
    _requested_amounts: dict[str, Decimal] = field(default_factory=dict)

    # Sprint 4 — (service_id, meter_number) tuples flagged for failure by
    # `will_reject_meter`. Kept as a set rather than a dict because the
    # hook is boolean: it's either poisoned or it isn't.
    _rejected_meters: set[tuple[str, str]] = field(default_factory=set)

    # Sprint 4 — (service_id, smartcard_number) tuples flagged by
    # `will_reject_smartcard`. Same rationale as `_rejected_meters`.
    _rejected_smartcards: set[tuple[str, str]] = field(default_factory=set)

    # request_id → voucher codes handed out for Showmax, so requery returns
    # the same codes as the original purchase.
    _vouchers: dict[str, list[str]] = field(default_factory=dict)

    # request_id → provider-specific delivery fields (cards, tokens, Pin)
    # handed out for an education purchase, so requery returns the same
    # codes as the original purchase.
    _education_raw: dict[str, dict] = field(default_factory=dict)

    # JAMB profile ids flagged for failure by `will_reject_jamb_profile`.
    _rejected_jamb_profiles: set[str] = field(default_factory=set)

    # Arguments of the latest international airtime purchase.
    last_intl_purchase: dict | None = None

    # ── Test hooks ──────────────────────────────────────────────────────

    def will_succeed(self, request_id: str) -> None:
        self._outcomes[request_id] = "success"

    def will_fail(self, request_id: str) -> None:
        self._outcomes[request_id] = "failed"

    def will_remain_pending(self, request_id: str) -> None:
        """Provider accepts the request but the upstream telco/DisCo
        hasn't confirmed yet — reconcile worker has to requery."""
        self._outcomes[request_id] = "pending"

    def will_partial(
        self, request_id: str, delivered_ngn: Decimal | None = None
    ) -> None:
        """Upstream delivered less than requested. If no explicit amount
        is given, the fake delivers `requested - 5.00` — enough to trigger
        the partial banner without caring about the exact value in tests."""
        self._outcomes[request_id] = "partial"
        if delivered_ngn is not None:
            self._partial_delivered[request_id] = delivered_ngn

    def will_reject_meter(self, service_id: str, meter_number: str) -> None:
        """Force `validate_meter` to raise ProviderPermanentFailure for
        this (service_id, meter_number) pair. Sprint 4 — B2."""
        self._rejected_meters.add((service_id, meter_number))

    def will_reject_smartcard(
        self, service_id: str, smartcard_number: str
    ) -> None:
        """Force `validate_smartcard` to raise ProviderPermanentFailure
        for this (service_id, smartcard_number) pair. Sprint 4 — B2."""
        self._rejected_smartcards.add((service_id, smartcard_number))

    def will_reject_jamb_profile(self, profile_id: str) -> None:
        """Force `validate_jamb_profile` to raise ProviderPermanentFailure
        for this profile id."""
        self._rejected_jamb_profiles.add(profile_id)

    # ── Protocol methods: airtime + data ───────────────────────────────

    async def purchase_airtime(
        self,
        *,
        request_id: str,
        service_id: str,
        phone: str,
        amount_ngn: Decimal,
    ) -> BillPurchaseResponse:
        self._requested_amounts[request_id] = amount_ngn
        self._transaction_ids[request_id] = f"vtp_{request_id[:12]}"
        return self._build_response(request_id, amount_ngn)

    async def purchase_data(
        self,
        *,
        request_id: str,
        service_id: str,
        phone: str,
        variation_code: str,
        amount_ngn: Decimal,
    ) -> BillPurchaseResponse:
        # Validate against the fake's plan catalog so an unknown
        # variation_code still trips the permanent-failure path (refund
        # test coverage). Real VTPass returns a non-000 code; the fake
        # mimics that by flagging the tx to fail before responding.
        plans = await self.list_data_plans(service_id=service_id)
        if not any(v.variation_code == variation_code for v in plans.variations):
            self.will_fail(request_id)
            return self._build_response(request_id, Decimal("0.00"))
        self._requested_amounts[request_id] = amount_ngn
        self._transaction_ids[request_id] = f"vtp_{request_id[:12]}"
        return self._build_response(request_id, amount_ngn)

    async def list_data_plans(self, *, service_id: str) -> DataPlanList:
        return DataPlanList(
            service_id=service_id,
            variations=_DEFAULT_PLANS.get(service_id, []),
        )

    # ── Protocol methods: electricity ──────────────────────────────────

    async def validate_meter(
        self,
        *,
        request_id: str,
        service_id: str,
        meter_number: str,
        meter_type: str,
    ) -> MeterValidation:
        if (service_id, meter_number) in self._rejected_meters:
            # Per B2 plan: reuse ProviderPermanentFailure rather than
            # introduce an InvalidMeter class — the method return type
            # already distinguishes validation from purchase paths.
            raise ProviderPermanentFailure(
                f"invalid meter {meter_number} on {service_id}"
            )
        disco_name = _DEFAULT_DISCOS.get(service_id, service_id.title())
        # Deterministic fabricated customer — derived from the meter
        # number so tests can assert equality across repeated calls
        # without tracking state on the client.
        return MeterValidation(
            service_id=service_id,
            meter_number=meter_number,
            customer_name=f"FAKE CUSTOMER {meter_number[-4:]}",
            address=f"{disco_name} Service Area, Lagos",
            meter_type=meter_type,
        )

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
        # `phone` is a Protocol addition in B3 for the real VTPass client
        # (VTPass requires it in /api/pay for electricity). The fake
        # ignores it — we still record on the (request_id → amount) map
        # and don't fabricate any SMS side-effect.
        _ = phone
        self._requested_amounts[request_id] = amount_ngn
        self._transaction_ids[request_id] = f"vtp_{request_id[:12]}"
        response = self._build_response(request_id, amount_ngn)
        # On successful outcomes (delivered — full or partial), VTPass
        # returns a meter token + kWh units. We mirror that shape in
        # raw so downstream tests can assert against it.
        if response.status == BillDeliveryStatus.delivered:
            token = _fake_token(request_id)
            units = _fake_units(response.delivered_amount_ngn)
            response = response.model_copy(
                update={"raw": {**response.raw, "token": token, "units": units}}
            )
        return response

    # ── Protocol methods: cable TV ─────────────────────────────────────

    async def validate_smartcard(
        self,
        *,
        request_id: str,
        service_id: str,
        smartcard_number: str,
    ) -> SmartcardValidation:
        if (service_id, smartcard_number) in self._rejected_smartcards:
            raise ProviderPermanentFailure(
                f"invalid smartcard {smartcard_number} on {service_id}"
            )
        # Pin the "current" plan to the first seeded variation for this
        # provider so a subsequent renew-purchase's catalog lookup
        # actually resolves. For providers without a seeded catalog we
        # fall back to a synthetic plan — tests that exercise renew must
        # stick to seeded providers (dstv / gotv / startimes / showmax).
        catalog = _DEFAULT_CABLE_PLANS.get(service_id, [])
        if catalog:
            current = catalog[0]
            plan_name = current.name
            plan_code = current.variation_code
            renewal = current.price_ngn
        else:
            plan_name = "Fake Compact Plan"
            plan_code = "fake-compact"
            renewal = Decimal("5000.00")
        return SmartcardValidation(
            service_id=service_id,
            smartcard_number=smartcard_number,
            customer_name=f"FAKE SUBSCRIBER {smartcard_number[-4:]}",
            current_plan_name=plan_name,
            current_plan_code=plan_code,
            status="active",
            renewal_amount_ngn=renewal,
        )

    async def list_cable_plans(self, *, service_id: str) -> CablePlanList:
        return CablePlanList(
            service_id=service_id,
            variations=_DEFAULT_CABLE_PLANS.get(service_id, []),
        )

    async def purchase_cable(
        self,
        *,
        request_id: str,
        service_id: str,
        smartcard_number: str,
        variation_code: str,
        amount_ngn: Decimal,
        subscription_type: str,
        phone: str,
        quantity: int = 1,
    ) -> BillPurchaseResponse:
        # Same safety pattern as purchase_data: look up the variation in
        # the seeded catalog so a client-spoofed code can't succeed.
        # subscription_type controls renew-vs-change at the wire level;
        # the catalog is keyed on the bare service_id regardless.
        plans = await self.list_cable_plans(service_id=service_id)
        match = next(
            (v for v in plans.variations if v.variation_code == variation_code),
            None,
        )
        if match is None:
            self.will_fail(request_id)
            return self._build_response(request_id, Decimal("0.00"))
        self._requested_amounts[request_id] = match.price_ngn
        self._transaction_ids[request_id] = f"vtp_{request_id[:12]}"
        return self._build_response(request_id, match.price_ngn)

    # ── Showmax ────────────────────────────────────────────────────────

    async def list_service_plans(self, *, service_id: str) -> CablePlanList:
        return CablePlanList(
            service_id=service_id,
            variations=(
                _DEFAULT_CABLE_PLANS.get(service_id)
                or _DEFAULT_EDUCATION_PLANS.get(service_id, [])
            ),
        )

    async def purchase_showmax(
        self,
        *,
        request_id: str,
        phone: str,
        variation_code: str,
        amount_ngn: Decimal,
    ) -> BillPurchaseResponse:
        plans = await self.list_service_plans(service_id="showmax")
        match = next(
            (v for v in plans.variations if v.variation_code == variation_code),
            None,
        )
        if match is None:
            self.will_fail(request_id)
            return self._build_response(request_id, Decimal("0.00"))
        self._requested_amounts[request_id] = match.price_ngn
        self._transaction_ids[request_id] = f"vtp_{request_id[:12]}"
        self._vouchers[request_id] = [f"FAKE-VOUCHER-{request_id[-8:]}"]
        return self._build_response(request_id, match.price_ngn)

    # ── Education ──────────────────────────────────────────────────────

    async def validate_jamb_profile(
        self,
        *,
        request_id: str,
        profile_id: str,
        variation_code: str,
    ) -> JambValidation:
        if profile_id in self._rejected_jamb_profiles:
            raise ProviderPermanentFailure(f"invalid jamb profile {profile_id}")
        return JambValidation(
            profile_id=profile_id,
            variation_code=variation_code,
            customer_name=f"FAKE CANDIDATE {profile_id[-4:]}",
        )

    async def purchase_education(
        self,
        *,
        request_id: str,
        service_id: str,
        variation_code: str,
        quantity: int,
        phone: str,
        amount_ngn: Decimal,
        profile_id: str | None = None,
    ) -> BillPurchaseResponse:
        plans = await self.list_service_plans(service_id=service_id)
        match = next(
            (v for v in plans.variations if v.variation_code == variation_code),
            None,
        )
        if match is None:
            self.will_fail(request_id)
            return self._build_response(request_id, Decimal("0.00"))
        total = match.price_ngn * quantity
        self._requested_amounts[request_id] = total
        self._transaction_ids[request_id] = f"vtp_{request_id[:12]}"
        tail = request_id[-6:]
        if service_id == "jamb":
            # Real shape: one string, "Pin : <digits>".
            raw = {"Pin": f"Pin : FAKEJAMB{tail}"}
        elif service_id == "waec-registration":
            raw = {"tokens": [f"FAKE-TOKEN-{tail}-{i}" for i in range(quantity)]}
        else:
            raw = {
                "cards": [
                    {"Serial": f"FAKE-SERIAL-{tail}-{i}", "Pin": f"FAKE-PIN-{tail}-{i}"}
                    for i in range(quantity)
                ]
            }
        self._education_raw[request_id] = raw
        return self._build_response(request_id, total)

    # ── Service catalog ────────────────────────────────────────────────

    async def list_services(self, *, identifier: str) -> ServiceCatalog:
        """Return a deterministic catalog mirroring the live VTPass
        sandbox response shape so tests can exercise the catalog endpoints
        without network. Catalogs match the live identifiers we proxy
        (airtime, data, tv-subscription, electricity-bill); other
        identifiers return an empty list."""
        return ServiceCatalog(
            identifier=identifier,
            services=_FAKE_CATALOGS.get(identifier, []),
        )

    # ── International airtime catalog ──────────────────────────────────

    async def list_intl_countries(self) -> list[IntlCountry]:
        # Includes NG on purpose: the real feed does, and BillService filters it.
        return list(_FAKE_INTL_COUNTRIES)

    async def list_intl_operators(self, *, country_code: str) -> list[IntlOperator]:
        return list(_FAKE_INTL_OPERATORS.get(country_code, []))

    # ── Status requery ─────────────────────────────────────────────────

    async def list_intl_variations(self, *, operator_id: str) -> IntlVariationList:
        return _FAKE_INTL_VARIATIONS.get(
            operator_id,
            IntlVariationList(operator_id=operator_id, currency="", variations=[]),
        )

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
        self.last_intl_purchase = {
            "recipient": recipient, "email": email, "country_code": country_code,
            "operator_id": operator_id, "variation_code": variation_code,
            "foreign_amount": foreign_amount,
        }
        # Like the real sandbox: the delivered amount echoes what was sent,
        # which is the foreign amount, not the naira charge.
        self._requested_amounts[request_id] = foreign_amount
        self._transaction_ids[request_id] = f"vtp_{request_id[:12]}"
        return self._build_response(request_id, foreign_amount)

    async def requery(self, *, request_id: str) -> BillPurchaseResponse:
        amount = self._requested_amounts.get(request_id, Decimal("0.00"))
        return self._build_response(request_id, amount)

    # ── Internals ──────────────────────────────────────────────────────

    def _build_response(
        self, request_id: str, requested: Decimal
    ) -> BillPurchaseResponse:
        outcome = self._outcomes.get(request_id, "success")

        if outcome == "success":
            return BillPurchaseResponse(
                request_id=request_id,
                transaction_id=self._transaction_ids.get(request_id, ""),
                status=BillDeliveryStatus.delivered,
                code="000",
                requested_amount_ngn=requested,
                delivered_amount_ngn=requested,
                description="TRANSACTION SUCCESSFUL",
                raw={
                    "code": "000", "status": "delivered", "fake": True,
                    **(
                        {"Voucher": list(self._vouchers[request_id])}
                        if request_id in self._vouchers else {}
                    ),
                    **self._education_raw.get(request_id, {}),
                },
            )
        if outcome == "partial":
            delivered = self._partial_delivered.get(
                request_id, max(requested - Decimal("5.00"), Decimal("0.00"))
            )
            return BillPurchaseResponse(
                request_id=request_id,
                transaction_id=self._transaction_ids.get(request_id, ""),
                status=BillDeliveryStatus.delivered,
                code="000",
                requested_amount_ngn=requested,
                delivered_amount_ngn=delivered,
                description="PARTIAL DELIVERY",
                raw={"code": "000", "status": "delivered", "partial": True, "fake": True},
            )
        if outcome == "pending":
            return BillPurchaseResponse(
                request_id=request_id,
                transaction_id=self._transaction_ids.get(request_id, ""),
                status=BillDeliveryStatus.pending,
                code="099",
                requested_amount_ngn=requested,
                delivered_amount_ngn=Decimal("0.00"),
                description="PENDING",
                raw={"code": "099", "status": "pending", "fake": True},
            )
        # failed
        return BillPurchaseResponse(
            request_id=request_id,
            transaction_id=self._transaction_ids.get(request_id, ""),
            status=BillDeliveryStatus.failed,
            code="016",
            requested_amount_ngn=requested,
            delivered_amount_ngn=Decimal("0.00"),
            description="TRANSACTION FAILED",
            raw={"code": "016", "status": "failed", "fake": True},
        )


# ── Deterministic helpers for electricity response fields ──────────────

def _fake_token(request_id: str) -> str:
    """20-digit meter token derived from the request_id. Deterministic
    (same request_id → same token) so requery-style tests stay stable
    without us having to persist the token."""
    # Strip non-digits, then pad/truncate to 20. `TMP-YYMMDD-…` contains
    # both digits and the stable TMP prefix counter — enough entropy
    # for test uniqueness; real VTPass tokens come from the DisCo.
    digits = "".join(c for c in request_id if c.isdigit())
    # Salt with a fixed prefix so short request_ids still produce 20 chars.
    padded = (digits + "00000000000000000000")[:20]
    # If request_id has no digits at all, padded is all zeros — still
    # valid for the "20 digit string" contract.
    return padded


def _fake_units(amount_ngn: Decimal) -> str:
    """kWh units as a 2-dp decimal string. ₦40/kWh is a typical
    prepaid tariff on Nigerian DisCos — close enough for tests."""
    units = (amount_ngn / Decimal("40")).quantize(Decimal("0.01"))
    return str(units)


# ── Seed catalogs ──────────────────────────────────────────────────────
#
# The fake's catalogs are intentionally illustrative, not exhaustive —
# they cover the provider IDs the real VTPass sandbox uses, enough to
# exercise the catalog-lookup + variation-code paths in BillService
# without pretending to stay in sync with VTPass's live catalog.

# Data plans (Sprint 3 — pre-existing).
_DEFAULT_PLANS: dict[str, list[DataPlanVariation]] = {
    "mtn-data": [
        DataPlanVariation(variation_code="mtn-100mb-daily",
                          name="100MB - 1 day",
                          price_ngn=Decimal("100.00"),
                          validity="1 day"),
        DataPlanVariation(variation_code="mtn-1gb-monthly",
                          name="1GB - 30 days",
                          price_ngn=Decimal("1000.00"),
                          validity="30 days"),
        DataPlanVariation(variation_code="mtn-3gb-monthly",
                          name="3GB - 30 days",
                          price_ngn=Decimal("2500.00"),
                          validity="30 days"),
    ],
    "airtel-data": [
        DataPlanVariation(variation_code="airtel-200mb-daily",
                          name="200MB - 1 day",
                          price_ngn=Decimal("200.00"),
                          validity="1 day"),
        DataPlanVariation(variation_code="airtel-2gb-monthly",
                          name="2GB - 30 days",
                          price_ngn=Decimal("1500.00"),
                          validity="30 days"),
    ],
    "glo-data": [
        DataPlanVariation(variation_code="glo-750mb-weekly",
                          name="750MB - 7 days",
                          price_ngn=Decimal("500.00"),
                          validity="7 days"),
    ],
    "etisalat-data": [
        DataPlanVariation(variation_code="9mobile-500mb-monthly",
                          name="500MB - 30 days",
                          price_ngn=Decimal("500.00"),
                          validity="30 days"),
    ],
    "glo-sme-data": [
        DataPlanVariation(variation_code="glo-sme-1gb-monthly",
                          name="1GB SME - 30 days",
                          price_ngn=Decimal("350.00"),
                          validity="30 days"),
        DataPlanVariation(variation_code="glo-sme-2gb-monthly",
                          name="2GB SME - 30 days",
                          price_ngn=Decimal("700.00"),
                          validity="30 days"),
    ],
}


# Sprint 4 — DisCo directory. Value is the display name used by the
# fake's fabricated address field. No price column because electricity
# is user-amount, not catalog-priced (cf. airtime).
_DEFAULT_DISCOS: dict[str, str] = {
    "ikeja-electric":       "Ikeja Electric",
    "eko-electric":         "Eko Electric",
    "abuja-electric":       "Abuja Electric",
    "ibadan-electric":      "Ibadan Electric",
    "enugu-electric":       "Enugu Electric",
    "portharcourt-electric": "Port Harcourt Electric",
    "kaduna-electric":      "Kaduna Electric",
    "jos-electric":         "Jos Electric",
    "kano-electric":        "Kano Electric",
    "benin-electric":       "Benin Electric",
}


# Sprint 4 — cable bouquet catalog. Prices are indicative of mid-2025
# Nigerian rates; tests only assert shape + specific known names, so
# drift here is OK as long as the name columns match.
_DEFAULT_CABLE_PLANS: dict[str, list[CablePlanVariation]] = {
    "dstv": [
        CablePlanVariation(variation_code="dstv-compact",
                           name="Compact",
                           price_ngn=Decimal("15500.00"),
                           validity="1 month"),
        CablePlanVariation(variation_code="dstv-compact-plus",
                           name="Compact Plus",
                           price_ngn=Decimal("25000.00"),
                           validity="1 month"),
        CablePlanVariation(variation_code="dstv-premium",
                           name="Premium",
                           price_ngn=Decimal("44500.00"),
                           validity="1 month"),
        CablePlanVariation(variation_code="dstv-access",
                           name="Access",
                           price_ngn=Decimal("9000.00"),
                           validity="1 month"),
    ],
    "gotv": [
        CablePlanVariation(variation_code="gotv-jinja",
                           name="Jinja",
                           price_ngn=Decimal("3900.00"),
                           validity="1 month"),
        CablePlanVariation(variation_code="gotv-jolli",
                           name="Jolli",
                           price_ngn=Decimal("5700.00"),
                           validity="1 month"),
        CablePlanVariation(variation_code="gotv-max",
                           name="Max",
                           price_ngn=Decimal("8500.00"),
                           validity="1 month"),
        CablePlanVariation(variation_code="gotv-supa",
                           name="Supa",
                           price_ngn=Decimal("11400.00"),
                           validity="1 month"),
    ],
    "startimes": [
        CablePlanVariation(variation_code="startimes-nova-weekly",
                           name="Nova Weekly",
                           price_ngn=Decimal("600.00"),
                           validity="1 week"),
        CablePlanVariation(variation_code="startimes-basic-monthly",
                           name="Basic Monthly",
                           price_ngn=Decimal("2600.00"),
                           validity="1 month"),
        CablePlanVariation(variation_code="startimes-smart-monthly",
                           name="Smart Monthly",
                           price_ngn=Decimal("3800.00"),
                           validity="1 month"),
        CablePlanVariation(variation_code="startimes-classic-monthly",
                           name="Classic Monthly",
                           price_ngn=Decimal("3000.00"),
                           validity="1 month"),
    ],
    "showmax": [
        # Real VTPass variation codes. full_3 matches the sandbox capture (8400);
        # sports-only-1 (3200) is from the VTPass docs, not a sandbox capture.
        CablePlanVariation(variation_code="full_3",
                           name="Full 3 Months",
                           price_ngn=Decimal("8400.00"),
                           validity="3 months"),
        CablePlanVariation(variation_code="sports-only-1",
                           name="Sports Only 1 Month",
                           price_ngn=Decimal("3200.00"),
                           validity="1 month"),
    ],
}


# Education catalogs. waecdirect/900 matches the sandbox capture (unit_price 900).
# The waec-registration and JAMB codes and prices are from the VTPass docs and
# the spec (utme-mock, utme-no-mock), not sandbox captures; prices indicative.
_DEFAULT_EDUCATION_PLANS: dict[str, list[CablePlanVariation]] = {
    "waec": [
        CablePlanVariation(variation_code="waecdirect",
                           name="WAEC Result Checker PIN",
                           price_ngn=Decimal("900.00")),
    ],
    "waec-registration": [
        CablePlanVariation(variation_code="waec-registraion",
                           name="WAEC GCE Registration PIN",
                           price_ngn=Decimal("14450.00")),
    ],
    "jamb": [
        CablePlanVariation(variation_code="utme-mock",
                           name="UTME PIN (with mock)",
                           price_ngn=Decimal("7700.00")),
        CablePlanVariation(variation_code="utme-no-mock",
                           name="UTME PIN (without mock)",
                           price_ngn=Decimal("6200.00")),
    ],
}


# Sprint 5 audit — fake service catalogs mirroring the live VTPass
# `/api/services?identifier=X` shapes. IDs are intentionally taken
# verbatim from the user-shared sandbox responses so any tests that
# go through the dynamic catalog path see realistic slugs (the live
# response uses `portharcourt-electric` and `yola-electric`, not
# `phed` / `yedc`).
def _stub(sid: str, name: str, *, min_amt: str = "100", max_amt: str = "500000",
          fee: str = "0 %", product_type: str = "flexible") -> ServiceCatalogEntry:
    return ServiceCatalogEntry.model_validate({
        "serviceID":        sid,
        "name":             name,
        "minimium_amount":  min_amt,
        "maximum_amount":   max_amt,
        "convinience_fee":  fee,
        "product_type":     product_type,
        "image":            f"https://sandbox.vtpass.com/resources/products/200X200/{sid}.jpg",
    })


_FAKE_CATALOGS: dict[str, list[ServiceCatalogEntry]] = {
    "airtime": [
        _stub("mtn",      "MTN Airtime VTU"),
        _stub("airtel",   "Airtel Airtime VTU"),
        _stub("glo",      "GLO Airtime VTU"),
        _stub("etisalat", "9mobile Airtime VTU"),
    ],
    "data": [
        _stub("mtn-data",      "MTN Data",      product_type="fix"),
        _stub("airtel-data",   "Airtel Data",   product_type="fix"),
        _stub("glo-data",      "GLO Data",      product_type="fix"),
        _stub("etisalat-data", "9mobile Data",  product_type="fix"),
        _stub("glo-sme-data",  "Glo SME Data",  product_type="fix"),
    ],
    "tv-subscription": [
        _stub("dstv",      "DSTV Subscription",     product_type="fix"),
        _stub("gotv",      "Gotv Payment",          product_type="fix"),
        _stub("startimes", "Startimes Subscription"),
        _stub("showmax",   "ShowMax",               product_type="fix"),
    ],
    "electricity-bill": [
        _stub(sid, label) for sid, label in _DEFAULT_DISCOS.items()
    ],
}
