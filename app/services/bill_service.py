"""BillService — wallet-first orchestration for airtime, data, and
(in Sprint 4) electricity + cable.

Invariants this service owns:

 1. **Wallet is the only payment source at this layer.** If the user
    didn't have enough balance when the request reached here, we raise
    `InsufficientBalance` and let the endpoint return 402. Top-up-then-
    pay is mobile-side orchestration; by the time we're called, the
    wallet is expected to cover the bill.

 2. **No money disappears.** Every debit is mirrored by exactly one of:
      • a successful bill delivery (happy path), or
      • a refund transaction + wallet credit of the same amount (failure
        path), or
      • a pending state that the reconcile worker resolves to one of
        the above within ~2 minutes.
    Partial delivery refunds the *difference*.

 3. **Refunds reuse Sprint 2's `create_refund`.** Same idempotency-by-
    original-reference guarantee, same `TransactionEvent` audit trail.

 4. **State machine is strict.** Only transitions declared in
    `TransactionService._ALLOWED` are attempted. A bill goes
    pending → processing → {success | failed} in the synchronous path
    and stays at processing when VTPass was transient/pending (reconcile
    worker finishes).
"""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from uuid import UUID, uuid4

# 9mobile is referred to as 'etisalat' on VTPass for historical reasons
# (the rebrand happened after VTPass slugged it). Mobile clients send the
# user-facing slug '9mobile'; we map here so the rest of the code (catalogs,
# admin, logs) can continue to refer to it as either term.
_NETWORK_ALIASES = {
    "9mobile": "etisalat",
    "9MOBILE": "etisalat",
    "glo-sme": "glo-sme",
    "GLO_SME": "glo-sme",
    "glo_sme": "glo-sme",
}


def _resolve_network_slug(network: str) -> str:
    """Return the canonical VTPass slug for a network identifier.

    Accepts user-facing names ('9mobile', 'glo-sme') or VTPass canonical
    slugs ('etisalat', 'glo-sme') and returns the lowercase canonical slug.
    """
    n = network.strip()
    return _NETWORK_ALIASES.get(n, n).lower()

from pydantic import TypeAdapter
from redis.asyncio import Redis
from redis.exceptions import RedisError, WatchError
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import settings
from app.core.item_keyring import ItemCryptoNotConfigured
from app.core.logger import log
from app.core.sealed_bytes import seal_bytes
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.payment import Payment, PaymentStatus
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.integrations.sogo.errors import SogoPermanentError, SogoTemporaryError
from app.integrations.vtpass.base import (
    BillProvider,
    ProviderPermanentFailure,
    ProviderTemporaryFailure,
)
from app.integrations.vtpass.client import IN_PROGRESS_CODES
from app.integrations.vtpass.schemas import (
    BillDeliveryStatus,
    BillPurchaseResponse,
    CablePlanList,
    CablePlanVariation,
    DataPlanList,
    IntlCountry,
    IntlOperator,
    IntlVariation,
    IntlVariationList,
    JambValidation,
    MeterValidation,
    ServiceCatalog,
    SmartcardValidation,
)
from app.services import transaction_facts_service as facts
from app.services.anchor_money_errors import (
    AccountFrozen,
    BalanceMoving,
    PaymentDeclined,
    PaymentsUnavailable,
    WalletFrozenUntilBvn,
)
from app.services.anchor_money_service import (
    CODE_DECLINED,
    CODE_FROZEN,
    CODE_INSUFFICIENT,
    AnchorMoneyService,
    DebitOutcome,
)
from app.services.anchor_rollout import balance_moving, public_switch_on
from app.services.betting_service import (
    SHARED_ACCOUNT_THRESHOLD,
    BettingLockUnavailable,
    BettingPurchaseInProgress,
    BettingService,
    account_fingerprint,
    mask_account_id,
)
from app.services.delivered_items import (
    DELIVERABLE_SERVICES,
    extract_delivered_items,
    extract_electricity_token_units,
    reveal_items,
    seal_items,
)
from app.services.epin_service import (
    EpinLockUnavailable,
    EpinPackStore,
    EpinProviderUnavailable,
    EpinPurchaseInProgress,
    EpinService,
    build_order,
)
from app.services.gift_card_service import (
    SOGO_TX_TYPES,
    GiftCardLockUnavailable,
    GiftCardPurchaseInProgress,
    GiftCardService,
    sogo_idempotency_key,
)
from app.services.notification_service import (
    NotificationEvent,
    build_bill_context,
)
from app.services.refund_router import credit_refund_ex
from app.services.transaction_gate import TransactionGate
from app.services.transaction_service import TransactionService
from app.services.wallet_service import (
    InsufficientBalance,
    WalletService,
    WalletSpendLocked,
)
from app.utils.references import new_transaction_reference

_INTL_COUNTRIES = TypeAdapter(list[IntlCountry])
_INTL_OPERATORS = TypeAdapter(list[IntlOperator])

# ── Result payload returned to the endpoint layer ────────────────────────

@dataclass(frozen=True, slots=True)
class BillResult:
    """What the endpoint hands back to mobile. The caller uses
    `tx.reference` to drive the status page polling; `response` is the
    normalized VTPass payload (for partial-delivery banners etc.)."""
    tx: Transaction
    response: BillPurchaseResponse


# ── Errors ───────────────────────────────────────────────────────────────

class DataPlanNotFound(Exception):
    """Client asked for a variation_code that VTPass doesn't know."""


class CablePlanNotFound(Exception):
    """Client asked for a variation_code that isn't in the provider's catalog."""


class IntlOperatorNotFound(Exception):
    """Operator is not a top-up operator of the requested country."""


class IntlVariationNotFound(Exception):
    """Client asked for a variation this operator does not sell."""


class InvalidIntlAmount(Exception):
    """Flexible amount missing or outside the variation's range."""

    def __init__(self, *, min_amount: Decimal | None, max_amount: Decimal | None) -> None:
        super().__init__("Amount is outside the allowed range")
        self.min_amount = min_amount
        self.max_amount = max_amount


class PriceChanged(Exception):
    """The price the user saw no longer matches the server's price. Raised
    before any transaction row or debit exists."""

    def __init__(self, *, current_amount: Decimal) -> None:
        super().__init__("Plan price changed")
        self.current_amount = current_amount


class EducationProductNotFound(Exception):
    """The variation_code is not in the live catalogue for this exam service."""


class InvalidEducationRequest(Exception):
    """Unknown education service, quantity out of range, or a JAMB purchase
    without a profile id. Raised before any transaction row exists."""


class JambValidationRequired(Exception):
    """No fresh JAMB profile validation for this user, profile and variation
    (never validated, expired after 5 minutes, or a different profile)."""


class CableRenewalUnavailable(Exception):
    """Renew requested but the smartcard validation cache is empty
    (user never validated, or 5-minute TTL expired), or the cached
    validation reports no active plan to renew."""


# Tx states that are already final — hitting any state-changing path
# with the tx in one of these would raise InvalidStateTransition. Used
# by BillService (sync purchase path), the vtpass webhook, and the
# reconcile worker — they all import from here (S3C-M10).
_TX_FINAL_STATES = {
    TransactionStatus.success,
    TransactionStatus.failed,
    TransactionStatus.refund_pending,
    TransactionStatus.refunded,
    TransactionStatus.refund_failed,
}


# Tx types where a failed upstream charge means the user was already
# debited, so a refund + wallet credit is owed. Wallet funding is
# intentionally OMITTED (S2C-1): a declined card never took money,
# there's nothing to refund. Single source of truth — webhooks.py
# and reconcile_tasks.py import from here (S3C-M10).
REFUNDABLE_ON_FAILURE = {
    TransactionType.airtime,
    TransactionType.data,
    TransactionType.electricity,
    TransactionType.cable,
    TransactionType.flight,
    TransactionType.education,
    TransactionType.international_airtime,
}


INTL_AIRTIME_SERVICE_ID = "foreign-airtime"

# Education: exam -> the VTPass service ids it covers. The exam name is also
# the availability flag (SERVICE_FLAGS key). Quantity 1 to 5 was proven for
# `waec` against the sandbox (docs/captures/vtpass-education).
# `waec-registration` stays at 1 until a quantity 2 capture exists (spec
# section 8); JAMB is always 1.
EDUCATION_EXAM_SERVICES: dict[str, tuple[str, ...]] = {
    "waec": ("waec", "waec-registration"),
    "jamb": ("jamb",),
}
EDUCATION_SERVICE_EXAM: dict[str, str] = {
    sid: exam for exam, sids in EDUCATION_EXAM_SERVICES.items() for sid in sids
}
EDUCATION_PROVIDER_LABELS = {
    "waec": "WAEC",
    "waec-registration": "WAEC",
    "jamb": "JAMB",
}
MAX_QUANTITY_WAEC = 5
EDUCATION_MAX_QUANTITY: dict[str, int] = {
    "waec": MAX_QUANTITY_WAEC,
    "waec-registration": 1,
    "jamb": 1,
}


# Display labels for cable providers — used only by the
# cable_activated notification template. Slug → display mapping is
# not authoritative elsewhere (the /bills/cable/providers endpoint
# carries its own view objects); keep this list in sync when a new
# provider lands.
_CABLE_PROVIDER_LABELS = {
    "dstv":      "DStv",
    "gotv":      "GOtv",
    "startimes": "StarTimes",
    "showmax":   "Showmax",
}


# Customer-facing copy for the failure email. Provider text (VTPass
# descriptions, exception messages) never reaches the customer.
_CUSTOMER_FAILURE_REASON = "The provider could not complete this purchase"


# ── Service ──────────────────────────────────────────────────────────────


class BillService:
    def __init__(
        self,
        *,
        db: Session,
        tx_svc: TransactionService,
        wallet_svc: WalletService,
        provider: BillProvider,
        redis: Redis,
        sogo=None,
        anchor_money=None,
    ) -> None:
        self._db = db
        self._tx = tx_svc
        self._wallet = wallet_svc
        self._provider = provider
        self._redis = redis
        self._sogo = sogo
        self._anchor_money = anchor_money
        # Optional per-request hook called with tx.reference right after the
        # tx row exists. The bills endpoints use it to stamp the reference on
        # the idempotency sentinel, so a crash after the debit still leaves a
        # reference for the 409 TX_IN_FLIGHT retry. Best effort: never raises.
        self.on_tx_created: Callable[[str], Awaitable[None]] | None = None

    # ── Public API ──────────────────────────────────────────────────────

    async def purchase_airtime(
        self,
        *,
        user_id: UUID,
        network: str,
        phone: str,
        amount_ngn: Decimal,
    ) -> BillResult:
        service_id = _resolve_network_slug(network)
        meta = {
            "network":    network.upper(),
            "phone":      phone,
            "service_id": service_id,
        }
        return await self._execute_bill(
            user_id=user_id,
            tx_type=TransactionType.airtime,
            amount=amount_ngn,
            meta=meta,
            provider_fn=lambda req_id: self._provider.purchase_airtime(
                request_id=req_id,
                service_id=service_id,
                phone=phone,
                amount_ngn=amount_ngn,
            ),
        )

    async def purchase_data(
        self,
        *,
        user_id: UUID,
        network: str,
        phone: str,
        variation_code: str,
    ) -> BillResult:
        service_id = f"{_resolve_network_slug(network)}-data"
        # Resolve price server-side — never trust a client-sent amount.
        # Routed through `list_data_plans` so the purchase pre-flight shares
        # the same 30-min Redis catalog cache the browse endpoint uses; on
        # cache hit this is ~5ms instead of ~1.5s.
        plans = await self.list_data_plans(network=network)
        match = next(
            (v for v in plans.variations if v.variation_code == variation_code),
            None,
        )
        if match is None:
            raise DataPlanNotFound(
                f"Unknown data plan {variation_code!r} for {service_id}"
            )
        meta = {
            "network":        network.upper(),
            "phone":          phone,
            "service_id":     service_id,
            "variation_code": variation_code,
            "plan_name":      match.name,
        }
        return await self._execute_bill(
            user_id=user_id,
            tx_type=TransactionType.data,
            amount=match.price_ngn,
            meta=meta,
            provider_fn=lambda req_id: self._provider.purchase_data(
                request_id=req_id,
                service_id=service_id,
                phone=phone,
                variation_code=variation_code,
                amount_ngn=match.price_ngn,
            ),
        )

    async def list_data_plans(self, *, network: str) -> DataPlanList:
        """Browse-flow catalog read. Cached 30 minutes in Redis to cut the
        ~1.8s VTPass round-trip on every plans-list hit. The purchase flow
        (``BillService.purchase_data``) still does its own live fetch to
        resolve the price, so a stale cache cannot cause a mis-charge —
        only an outdated UI list, which the purchase pre-flight re-checks.
        """
        service_id = f"{_resolve_network_slug(network)}-data"
        cache_key = f"vtpass:data_plans:{service_id}"
        try:
            cached = await self._redis.get(cache_key)
        except RedisError as exc:
            log.warning("list_data_plans: cache read failed: %s", exc)
            cached = None
        if cached is not None:
            return DataPlanList.model_validate_json(cached)
        plans = await self._provider.list_data_plans(service_id=service_id)
        try:
            await self._redis.set(cache_key, plans.model_dump_json(), ex=1800)
        except RedisError as exc:
            log.warning("list_data_plans: cache write failed: %s", exc)
        return plans

    async def list_service_catalog(self, *, identifier: str) -> "ServiceCatalog":
        """Fetch + cache the VTPass service catalog for a category. The
        catalog rarely changes (DisCos, networks, cable providers are
        stable); we cache for 24h to avoid hammering VTPass on every
        endpoint hit. On cache miss we go live; on VTPass failure we
        re-raise so the endpoint can return 503.

        Replaces the hardcoded `_NETWORK_CATALOG` / `_CABLE_CATALOG`
        slugs we used to maintain by hand — the live response uses
        `portharcourt-electric` and `yola-electric`, not `phed` /
        `yedc`, and our static lists had drifted.
        """
        cache_key = f"vtpass:catalog:{identifier}"
        try:
            cached = await self._redis.get(cache_key)
        except RedisError as exc:
            log.warning(
                "list_service_catalog: cache read failed: %s", exc,
            )
            cached = None
        if cached is not None:
            return ServiceCatalog.model_validate_json(cached)

        catalog = await self._provider.list_services(identifier=identifier)
        try:
            await self._redis.set(
                cache_key, catalog.model_dump_json(), ex=86400,  # 24h
            )
        except RedisError as exc:
            log.warning(
                "list_service_catalog: cache write failed: %s", exc,
            )
        return catalog

    async def list_intl_countries(self) -> list[IntlCountry]:
        """International airtime destinations, NG excluded (domestic airtime
        has its own flow), sorted by name, cached 24h."""
        cache_key = "vtpass:intl:countries"
        try:
            cached = await self._redis.get(cache_key)
        except RedisError as exc:
            log.warning("list_intl_countries: cache read failed: %s", exc)
            cached = None
        if cached is not None:
            return _INTL_COUNTRIES.validate_json(cached)

        raw = await self._provider.list_intl_countries()
        countries = sorted(
            (c for c in raw if c.code != "NG"), key=lambda c: c.name.lower()
        )
        if not countries:
            # A 200 with no destinations is a provider fault. Never cache it:
            # it would blank the catalog for everyone for 24h.
            raise ProviderTemporaryFailure("empty international airtime country list")
        try:
            await self._redis.set(
                cache_key, _INTL_COUNTRIES.dump_json(countries).decode(), ex=86400,
            )
        except RedisError as exc:
            log.warning("list_intl_countries: cache write failed: %s", exc)
        return countries

    async def list_intl_operators(self, *, country_code: str) -> list[IntlOperator]:
        """Top-up operators for one country, cached 24h. An empty list is
        returned but never cached: a flaky product-types answer also looks
        empty, and the purchase route checks operators against this list."""
        cache_key = f"vtpass:intl:operators:{country_code}"
        try:
            cached = await self._redis.get(cache_key)
        except RedisError as exc:
            log.warning("list_intl_operators: cache read failed: %s", exc)
            cached = None
        if cached is not None:
            return _INTL_OPERATORS.validate_json(cached)

        operators = await self._provider.list_intl_operators(country_code=country_code)
        if operators:
            try:
                await self._redis.set(
                    cache_key, _INTL_OPERATORS.dump_json(operators).decode(), ex=86400,
                )
            except RedisError as exc:
                log.warning("list_intl_operators: cache write failed: %s", exc)
        return operators

    async def purchase_electricity(
        self,
        *,
        user_id: UUID,
        service_id: str,      # DisCo slug, e.g. "ikeja-electric"
        meter_number: str,
        meter_type: str,      # "prepaid" | "postpaid"
        phone: str,           # user's phone — VTPass wire requirement (B3)
        amount_ngn: Decimal,
    ) -> BillResult:
        """Debit-and-deliver a DisCo top-up. Shares the 6-step
        ``_execute_bill`` machinery with airtime/data — the electricity-
        specific bit is persisting the VTPass-returned meter ``token`` +
        kWh ``units`` to ``tx.meta`` once delivery lands.

        The token/units persistence is deliberately AFTER ``_execute_bill``
        returns. ``apply_provider_result`` (inside ``_execute_bill``)
        already commits the state transition + any partial_delivery meta,
        so this update is its own commit on an already-final tx row.

        The guard is ``BillDeliveryStatus.delivered`` — which covers BOTH
        full and partial deliveries. VTPass returns a meter token on
        partial too (the DisCo loaded what it could), so we persist there
        as well and layer on top of the shortfall meta. Pending / failed
        skip this path entirely (no token available to persist, and the
        reconcile worker will write it from the requery response if the
        pending tx later lands as delivered).
        """
        meta = {
            "service_id":   service_id,
            "meter_number": meter_number,
            "meter_type":   meter_type,
            "phone":        phone,
        }
        # Receipt data: carry the DisCo-registered customer name from the
        # per-user meter-validation cache onto the tx. Best-effort — a cache
        # miss or Redis/parse error must never fail a purchase. The address
        # is deliberately NOT copied.
        customer_name = await self._cached_meter_customer_name(
            user_id=user_id, service_id=service_id, meter_number=meter_number,
        )
        if customer_name:
            meta["customer_name"] = customer_name
        result = await self._execute_bill(
            user_id=user_id,
            tx_type=TransactionType.electricity,
            amount=amount_ngn,
            meta=meta,
            provider_fn=lambda req_id: self._provider.purchase_electricity(
                request_id=req_id,
                service_id=service_id,
                meter_number=meter_number,
                meter_type=meter_type,
                amount_ngn=amount_ngn,
                phone=phone,
            ),
        )

        # Post-processor: if the provider delivered (full or partial) and
        # returned a token or units, persist them on tx.meta. Sprint 4
        # B22 review: the previous pattern read `result.tx.meta`, merged
        # in-memory, and committed — a second unlocked commit that could
        # clobber any concurrent writer (e.g. a webhook callback adding
        # `vtpass_transaction_id` while _execute_bill was in-flight).
        # Fix: re-fetch the row under `SELECT ... FOR UPDATE`, merge on
        # top of the CURRENT DB state, and commit atomically. This is
        # the same pattern `apply_provider_result` uses for webhook
        # updates, so both writers now serialize on the same row lock.
        if result.response.status == BillDeliveryStatus.delivered:
            raw = result.response.raw or {}
            token, units = extract_electricity_token_units(raw)
            patch: dict[str, str] = {}
            if token:
                patch["token"] = token
            if units:
                patch["units"] = units
            if patch:
                # Sprint 4 B29 (B-I2 follow-up): `SELECT ... FOR UPDATE`
                # locks the DB row, but SQLAlchemy's identity map will
                # return the cached instance with STALE attributes if
                # the tx is already tracked in the session (always is —
                # _execute_bill just created it). A concurrent writer's
                # commit would be silently clobbered by our merge of
                # cached_meta + patch.
                #
                # Fix: `Session.expire(result.tx)` marks all attributes
                # as stale so the next access (or explicit refresh)
                # re-reads from the DB. Combined with
                # `populate_existing=True` on the SELECT, the row lock
                # acquires AND returns the fresh DB state — any
                # concurrent webhook write that committed before we
                # acquired the lock is visible to our merge.
                #
                # This bug was latent in the original B22 fix; the B29-
                # strengthened regression test (separate Session
                # simulating a real Celery / webhook handler) revealed
                # it. A Postgres deploy with SERIALIZABLE would not
                # have saved us — the issue is ORM-level cache, not DB
                # isolation.
                self._db.expire(result.tx)
                locked_tx = self._db.execute(
                    select(Transaction)
                    .where(Transaction.id == result.tx.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                ).scalar_one()
                locked_tx.meta = {**(locked_tx.meta or {}), **patch}
                flag_modified(locked_tx, "meta")
                self._db.commit()
                # Refresh the in-memory tx on the BillResult so the
                # endpoint (and _notify_bill_success downstream) sees
                # the merged meta, not the stale pre-patch copy.
                self._db.refresh(result.tx)
        return result

    async def _cached_meter_customer_name(
        self, *, user_id: UUID, service_id: str, meter_number: str,
    ) -> str | None:
        key = f"bill_validate:meter:{user_id}:{service_id}:{meter_number}"
        try:
            cached = await self._redis.get(key)
            if cached is None:
                return None
            name = MeterValidation.model_validate_json(cached).customer_name
        except (RedisError, ValueError) as exc:
            log.warning("purchase_electricity: customer_name lookup skipped: %s", exc)
            return None
        return name.strip() or None

    # ── Electricity: meter validation (no tx row, no wallet debit) ──────

    async def validate_meter(
        self,
        *,
        user_id: UUID,
        service_id: str,
        meter_number: str,
        meter_type: str,
    ) -> MeterValidation:
        """Validate a DisCo meter number via the provider, with a 5-minute
        per-user Redis cache.

        Validation is NOT a transaction — no `Transaction` row is created,
        no wallet debit is issued. VTPass's merchant-verify endpoint still
        wants a `request_id`, so we mint a throwaway reference with a
        ``TMP-MV`` prefix so ops can tell validation refs from real tx
        refs in logs.

        Cache key includes the user_id so we never surface one user's
        lookup to another (defence-in-depth — the DisCo response has the
        customer's name + address, and while two different users could
        legitimately query the same meter, we'd rather hit VTPass twice
        than leak a cached identity across user contexts).

        Failure modes are re-raised unwrapped so the endpoint layer can
        map them to 400 (permanent) / 503 (temporary). Neither failure
        populates the cache — caching a transient failure would prolong
        the outage, and caching a permanent failure makes legitimate
        retries after the user fixes a typo pointlessly slow.
        """
        key = f"bill_validate:meter:{user_id}:{service_id}:{meter_number}"

        # 1. Cache lookup — fast-path the common "user submits then edits
        #    one character" pattern. Redis outages must NOT block validation
        #    (no money at stake here); degrade to "call VTPass every time".
        try:
            cached = await self._redis.get(key)
        except RedisError as exc:
            log.warning(
                "validate_meter: cache read failed, falling through to provider: %s",
                exc,
            )
            cached = None

        if cached is not None:
            return MeterValidation.model_validate_json(cached)

        # 2. Cache miss — mint a validation-only reference and hit VTPass.
        # VTPass rejects request_ids with non-alphanumeric chars after
        # position 12, so the prefix is "TMPMV" (meter-validation), not
        # "TMP-MV" — the hyphen would cause a silent pending-forever.
        request_id = new_transaction_reference(
            user_id=str(user_id), prefix="TMPMV",
        )
        # Any ProviderPermanentFailure / ProviderTemporaryFailure bubbles
        # up untouched; we intentionally do NOT catch-and-cache.
        validation = await self._provider.validate_meter(
            request_id=request_id,
            service_id=service_id,
            meter_number=meter_number,
            meter_type=meter_type,
        )

        # 3. Success → cache for 5 minutes. pydantic's JSON round-trip
        #    handles Decimal + enum serialization for us. Cache write
        #    failure is non-fatal — we've already produced the result,
        #    so just log and return.
        try:
            await self._redis.set(key, validation.model_dump_json(), ex=300)
        except RedisError as exc:
            log.warning(
                "validate_meter: cache write failed, continuing without caching: %s",
                exc,
            )
        return validation

    # ── Cable TV: smartcard validation (no tx row, no wallet debit) ─────

    async def validate_smartcard(
        self,
        *,
        user_id: UUID,
        service_id: str,
        smartcard_number: str,
    ) -> SmartcardValidation:
        """Validate a cable smartcard / IUC number via the provider, with a
        5-minute per-user Redis cache.

        Structurally mirrors ``validate_meter`` — no ``Transaction`` row,
        no wallet debit, just a caching passthrough onto the provider.
        Differences from meter validation:
          * cache key uses a ``:smartcard:`` segment so we never collide
            with a meter cache entry under the same user + service;
          * no ``meter_type`` axis — cable smartcards have only one
            identity (the IUC number);
          * request-id prefix is ``TMP-SCV`` so ops can distinguish
            smartcard validation refs from meter validation refs in logs.

        Inactive smartcards (active=False at the client layer) are
        *successful* validations — B3 already returns a SmartcardValidation
        with ``status="inactive"`` rather than raising. We cache that
        outcome exactly like an active card; the UI decides how to render.
        Only non-000 responses raise ProviderPermanentFailure and bypass
        the cache — same rationale as validate_meter: don't force the user
        to wait out a TTL after fixing a typo.
        """
        key = f"bill_validate:smartcard:{user_id}:{service_id}:{smartcard_number}"

        # 1. Cache lookup. Redis outages must NOT block validation; degrade
        #    to "call VTPass every time" on RedisError.
        try:
            cached = await self._redis.get(key)
        except RedisError as exc:
            log.warning(
                "validate_smartcard: cache read failed, falling through to provider: %s",
                exc,
            )
            cached = None

        if cached is not None:
            return SmartcardValidation.model_validate_json(cached)

        # 2. Cache miss — mint a validation-only reference (TMP-SCV prefix
        #    distinguishes smartcard refs from meter refs in logs) and
        #    hit VTPass. Permanent / temporary failures bubble up unwrapped;
        #    we intentionally do NOT catch-and-cache on the error path.
        # See the TMPMV note in validate_meter — hyphens after position
        # 12 break VTPass's request_id parser, so the marker is "TMPSCV".
        request_id = new_transaction_reference(
            user_id=str(user_id), prefix="TMPSCV",
        )
        validation = await self._provider.validate_smartcard(
            request_id=request_id,
            service_id=service_id,
            smartcard_number=smartcard_number,
        )

        # 3. Success (including status="inactive") → cache for 5 minutes.
        #    Cache write failure is non-fatal — we've already produced the
        #    result, so just log and return.
        try:
            await self._redis.set(key, validation.model_dump_json(), ex=300)
        except RedisError as exc:
            log.warning(
                "validate_smartcard: cache write failed, continuing without caching: %s",
                exc,
            )
        return validation

    # ── Cable TV: bouquet catalog (no tx row, no wallet debit) ──────────

    async def list_cable_plans(
        self,
        *,
        service_id: str,       # provider slug, e.g. "dstv"
        mode: str,             # "renew" | "change"
    ) -> CablePlanList:
        """Return the cable bouquet catalog for a provider.

        ``mode`` is a BillService-layer concept (not a provider concept):

          * ``"change"`` — the user wants to switch bouquets; they need
            the FULL catalog so they can pick any plan.
          * ``"renew"`` — the user wants to renew the bouquet they're
            already on. Ideally the UI would show only the matching plan
            from the catalog. **We deliberately don't filter that here**:
            the "currently-active plan" comes from the smartcard
            validation response (``SmartcardValidation.current_plan_code``),
            not from the catalog, and doing the join at this service layer
            would mean threading ``smartcard_number`` through this method
            and mixing concerns. The endpoint / mobile layer already has
            the cached validate_smartcard response; it owns the filter.
            So for both modes we return the full catalog, and the caller
            filters by ``current_plan_code`` in the renew flow.

        Cached 30 minutes in Redis (browse only). The purchase flow
        (``purchase_cable`` change mode) does its own live fetch to
        resolve the price, so a stale cache cannot mis-charge.
        """
        if mode not in ("renew", "change"):
            raise ValueError("mode must be 'renew' or 'change'")
        cache_key = f"vtpass:cable_plans:{service_id}"
        try:
            cached = await self._redis.get(cache_key)
        except RedisError as exc:
            log.warning("list_cable_plans: cache read failed: %s", exc)
            cached = None
        if cached is not None:
            return CablePlanList.model_validate_json(cached)
        plans = await self._provider.list_cable_plans(service_id=service_id)
        try:
            await self._redis.set(cache_key, plans.model_dump_json(), ex=1800)
        except RedisError as exc:
            log.warning("list_cable_plans: cache write failed: %s", exc)
        return plans

    # ── Cable TV: purchase (renew + change) ─────────────────────────────

    async def purchase_cable(
        self,
        *,
        user_id: UUID,
        service_id: str,                    # base slug, e.g. "dstv"
        smartcard_number: str,
        mode: str,                          # "renew" | "change"
        phone: str,                         # user.phone — VTPass wire requirement
        variation_code: str | None = None,
    ) -> BillResult:
        """Purchase a cable subscription in one of two modes.

        ``renew``: caller does NOT supply ``variation_code``. We read the
        smartcard's ``current_plan_code`` + ``renewal_amount_ngn`` from
        the cached ``SmartcardValidation`` (populated by ``validate_smartcard``
        within the last 5 minutes). Wire ``serviceID`` stays at the base
        slug (e.g. ``"dstv"``).

        ``change``: caller supplies ``variation_code``. We fetch the bouquet
        catalog and server-resolve the price — never trust a client-sent
        amount (cf. S3 data-plan precedent). Wire ``serviceID`` stays
        as the bare slug; the renew-vs-change distinction lives in the
        ``subscription_type`` body field (DSTV/GOtv) or is absorbed
        into the variation_code (StarTimes) — see ``VTPassClient.purchase_cable``
        for the per-provider wire shape.

        Mode validation happens FIRST so a programmer-typo "renewal" / "switch"
        fails fast with a ValueError rather than surfacing as "cache empty".
        """
        # 1. Mode validation FIRST — before any cache / catalog lookup.
        if mode not in ("renew", "change"):
            raise ValueError("mode must be 'renew' or 'change'")

        if mode == "renew":
            # Renew ignores any client-sent variation_code; source of truth
            # is the cached SmartcardValidation written by validate_smartcard.
            key = (
                f"bill_validate:smartcard:{user_id}:{service_id}:{smartcard_number}"
            )
            try:
                cached = await self._redis.get(key)
            except RedisError as exc:
                # Treat a Redis outage as "renewal cache unavailable" — we
                # have no other way to know the current plan / price, and
                # we refuse to guess (spoof prevention).
                log.warning(
                    "purchase_cable[renew]: cache read failed: %s", exc,
                )
                cached = None
            if cached is None:
                raise CableRenewalUnavailable(
                    "Validate smartcard first; renewal cache expired."
                )
            validation = SmartcardValidation.model_validate_json(cached)
            if not validation.current_plan_code:
                raise CableRenewalUnavailable(
                    "Smartcard has no active plan to renew."
                )
            resolved_code = validation.current_plan_code
            plan_name = validation.current_plan_name
            price = validation.renewal_amount_ngn
        else:  # mode == "change"
            if variation_code is None:
                raise ValueError("variation_code required for mode=change")
            # Cached via list_cable_plans (shared with the browse endpoint).
            plans = await self.list_cable_plans(service_id=service_id, mode=mode)
            match = next(
                (v for v in plans.variations if v.variation_code == variation_code),
                None,
            )
            if match is None:
                raise CablePlanNotFound(
                    f"Unknown cable plan {variation_code!r} for {service_id}"
                )
            resolved_code = variation_code
            plan_name = match.name
            price = match.price_ngn

        meta = {
            "service_id":       service_id,
            "smartcard_number": smartcard_number,
            "mode":             mode,                # for pay-again + audit
            "plan_code":        resolved_code,
            "plan_name":        plan_name,
        }
        # Per VTPass docs the renew/change distinction is the
        # `subscription_type` body field, not a `-change` serviceID
        # variant — we forward `mode` straight through. `phone` and
        # `quantity` are also required by VTPass for cable purchases.
        return await self._execute_bill(
            user_id=user_id,
            tx_type=TransactionType.cable,
            amount=price,
            meta=meta,
            provider_fn=lambda req_id: self._provider.purchase_cable(
                request_id=req_id,
                service_id=service_id,
                smartcard_number=smartcard_number,
                variation_code=resolved_code,
                amount_ngn=price,
                subscription_type=mode,
                phone=phone,
                quantity=1,
            ),
        )

    # ── Showmax: plan catalog + purchase ────────────────────────────────

    async def list_intl_variations(self, *, operator_id: str) -> IntlVariationList:
        """Priced products of one operator, cached 30 minutes for browsing.
        Live operators can answer with no variations on a repeat call, so an
        empty list is returned but never cached."""
        cache_key = f"vtpass:intl:variations:{operator_id}"
        try:
            cached = await self._redis.get(cache_key)
        except RedisError as exc:
            log.warning("list_intl_variations: cache read failed: %s", exc)
            cached = None
        if cached is not None:
            return IntlVariationList.model_validate_json(cached)

        out = await self._provider.list_intl_variations(operator_id=operator_id)
        if out.variations:
            try:
                await self._redis.set(cache_key, out.model_dump_json(), ex=1800)
            except RedisError as exc:
                log.warning("list_intl_variations: cache write failed: %s", exc)
        return out

    async def list_service_plans(self, service_id: str) -> CablePlanList:
        """Plan catalogue for a non-cable service (Showmax), cached 30
        minutes for browsing. Variations are de-duplicated by code, since
        VTPass can repeat them."""
        cache_key = f"vtpass:plans:{service_id}"
        try:
            cached = await self._redis.get(cache_key)
        except RedisError as exc:
            log.warning("list_service_plans: cache read failed: %s", exc)
            cached = None
        if cached is not None:
            return CablePlanList.model_validate_json(cached)
        return await self._fetch_service_plans(service_id)

    async def _fetch_service_plans(self, service_id: str) -> CablePlanList:
        """Live fetch, de-duplicated, written back to the browse cache."""
        raw = await self._provider.list_service_plans(service_id=service_id)
        if not raw.variations:
            # A 200 with no plans is a provider fault, not a catalogue.
            # Never cache it: it would blank plans for everyone.
            raise ProviderTemporaryFailure(
                f"empty {service_id} plan catalogue from provider"
            )
        seen: set[str] = set()
        unique = []
        for v in raw.variations:
            if v.variation_code in seen:
                continue
            seen.add(v.variation_code)
            unique.append(v)
        plans = CablePlanList(service_id=raw.service_id, variations=unique)
        try:
            await self._redis.set(
                f"vtpass:plans:{service_id}", plans.model_dump_json(), ex=1800,
            )
        except RedisError as exc:
            log.warning("list_service_plans: cache write failed: %s", exc)
        return plans

    async def purchase_showmax(
        self,
        *,
        user_id: UUID,
        phone: str,
        variation_code: str,
        expected_amount: Decimal,
    ) -> BillResult:
        """Buy a Showmax plan. The user pays the plan price plus the visible
        service fee; VTPass is sent the plan price only. The total is
        resolved from a live catalogue fetch (never the browse cache) and
        compared with ``expected_amount`` BEFORE a transaction row exists,
        so a stale price debits nothing."""
        plans = await self._fetch_service_plans("showmax")
        match = next(
            (v for v in plans.variations if v.variation_code == variation_code),
            None,
        )
        if match is None:
            raise CablePlanNotFound(f"Unknown Showmax plan {variation_code!r}")
        price = match.price_ngn
        fee = settings.BILL_SHOWMAX_SERVICE_FEE
        total = price + fee
        if total != expected_amount:
            raise PriceChanged(current_amount=total)

        meta = {
            "service_id": "showmax",
            "provider":   "Showmax",
            "phone":      phone,
            "plan_code":  variation_code,
            "plan_name":  match.name,
            "plan_price": str(price),
            "quantity":   1,
        }
        return await self._execute_bill(
            user_id=user_id,
            tx_type=TransactionType.cable,
            amount=total,
            fee=fee,
            meta=meta,
            provider_fn=lambda req_id: self._provider.purchase_showmax(
                request_id=req_id,
                phone=phone,
                variation_code=variation_code,
                amount_ngn=price,
            ),
        )

    # ── International airtime purchase ──────────────────────────────────

    async def purchase_intl_airtime(
        self,
        *,
        user_id: UUID,
        country_code: str,
        operator_id: str,
        variation_code: str,
        recipient: str,
        foreign_amount: Decimal | None,
        expected_amount: Decimal,
        customer_phone: str,
        email: str,
    ) -> BillResult:
        """Buy top-up for a foreign number at face value, no fee. The naira
        charge is resolved from a live fetch (never the browse cache) and
        compared with ``expected_amount`` BEFORE a transaction row exists."""
        operators = await self.list_intl_operators(country_code=country_code)
        operator = next((o for o in operators if o.operator_id == operator_id), None)
        if operator is None:
            raise IntlOperatorNotFound(f"Unknown operator for {country_code}")

        live = await self._provider.list_intl_variations(operator_id=operator_id)
        if not live.variations:
            raise ProviderTemporaryFailure("empty international airtime variation list")
        match = next(
            (v for v in live.variations if v.variation_code == variation_code),
            None,
        )
        if match is None:
            raise IntlVariationNotFound(f"Unknown variation {variation_code!r}")

        units, charge = _intl_charge(match, foreign_amount)
        if charge != expected_amount:
            raise PriceChanged(current_amount=charge)

        meta = {
            "service_id":       INTL_AIRTIME_SERVICE_ID,
            "provider":         operator.name,
            "phone":            recipient,
            "country_code":     country_code,
            "operator_id":      operator_id,
            "plan_code":        variation_code,
            "plan_name":        match.name,
            "quantity":         1,
            "foreign_amount":   str(units),
            "foreign_currency": live.currency,
            "rate":             str(match.rate) if match.rate is not None else None,
        }
        return await self._execute_bill(
            user_id=user_id,
            tx_type=TransactionType.international_airtime,
            amount=charge,
            meta=meta,
            provider_fn=lambda req_id: self._provider.purchase_intl_airtime(
                request_id=req_id,
                recipient=recipient,
                customer_phone=customer_phone,
                email=email,
                country_code=country_code,
                operator_id=operator_id,
                variation_code=variation_code,
                foreign_amount=units,
                amount_ngn=charge,
            ),
        )

    # ── Education: products, JAMB validation, purchase ──────────────────

    async def list_education_products(
        self, exam: str
    ) -> tuple[list[tuple[str, CablePlanVariation]], list[str]]:
        """Products for an exam as ``(service_id, variation)`` pairs plus the
        service ids whose catalogue failed, from the 30-minute plan cache.
        If one service of the exam is down the others are still returned;
        only when all fail does the error propagate (nothing to show)."""
        out: list[tuple[str, CablePlanVariation]] = []
        unavailable: list[str] = []
        last_exc: Exception | None = None
        for service_id in EDUCATION_EXAM_SERVICES[exam]:
            try:
                plans = await self.list_service_plans(service_id)
            except (ProviderPermanentFailure, ProviderTemporaryFailure) as exc:
                log.warning(
                    "list_education_products: %s unavailable: %s",
                    service_id, type(exc).__name__,
                )
                last_exc = exc
                unavailable.append(service_id)
                continue
            out.extend((service_id, v) for v in plans.variations)
        if not out and last_exc is not None:
            raise last_exc
        return out, unavailable

    @staticmethod
    def _jamb_key(user_id: UUID, profile_id: str, variation_code: str) -> str:
        return f"bill_validate:jamb:{user_id}:{profile_id}:{variation_code}"

    async def validate_jamb_profile(
        self,
        *,
        user_id: UUID,
        profile_id: str,
        variation_code: str,
    ) -> JambValidation:
        """Look up a JAMB profile, cached 5 minutes per user, profile and
        variation. No Transaction row, no debit. A successful validation is
        the precondition for ``purchase_education`` on JAMB, so only
        successes are cached; failures re-raise unwrapped."""
        key = self._jamb_key(user_id, profile_id, variation_code)
        try:
            cached = await self._redis.get(key)
        except RedisError as exc:
            log.warning("validate_jamb_profile: cache read failed: %s", exc)
            cached = None
        if cached is not None:
            return JambValidation.model_validate_json(cached)

        request_id = new_transaction_reference(user_id=str(user_id), prefix="TMPMV")
        validation = await self._provider.validate_jamb_profile(
            request_id=request_id,
            profile_id=profile_id,
            variation_code=variation_code,
        )
        try:
            await self._redis.set(key, validation.model_dump_json(), ex=300)
        except RedisError as exc:
            log.warning("validate_jamb_profile: cache write failed: %s", exc)
        return validation

    async def _cached_jamb_validation(
        self, *, user_id: UUID, profile_id: str, variation_code: str
    ) -> JambValidation | None:
        try:
            cached = await self._redis.get(
                self._jamb_key(user_id, profile_id, variation_code)
            )
            if cached is None:
                return None
            return JambValidation.model_validate_json(cached)
        except (RedisError, ValueError) as exc:
            # Fail closed: without proof of validation, no JAMB debit.
            log.warning("purchase_education: jamb validation read failed: %s", exc)
            return None

    async def purchase_education(
        self,
        *,
        user_id: UUID,
        service_id: str,
        variation_code: str,
        quantity: int,
        expected_amount: Decimal,
        phone: str,
        profile_id: str | None = None,
    ) -> BillResult:
        """Buy WAEC checker / registration PINs or a JAMB PIN. The user pays
        unit price x quantity, resolved from a live catalogue fetch (never
        the browse cache) and compared with ``expected_amount`` (the total)
        BEFORE a transaction row exists. JAMB additionally needs a fresh
        profile validation for exactly this profile and variation."""
        exam = EDUCATION_SERVICE_EXAM.get(service_id)
        if exam is None:
            raise InvalidEducationRequest(f"Unknown education service {service_id!r}")
        max_qty = EDUCATION_MAX_QUANTITY[service_id]
        if not 1 <= quantity <= max_qty:
            raise InvalidEducationRequest(
                f"Quantity must be between 1 and {max_qty} for {service_id}"
            )
        if exam == "jamb" and not profile_id:
            raise InvalidEducationRequest("JAMB needs a profile id")

        validation: JambValidation | None = None
        if exam == "jamb":
            assert profile_id is not None
            validation = await self._cached_jamb_validation(
                user_id=user_id, profile_id=profile_id, variation_code=variation_code,
            )
            if validation is None:
                raise JambValidationRequired(
                    "Verify the JAMB profile before buying"
                )

        plans = await self._fetch_service_plans(service_id)
        match = next(
            (v for v in plans.variations if v.variation_code == variation_code),
            None,
        )
        if match is None:
            raise EducationProductNotFound(
                f"Unknown {service_id} product {variation_code!r}"
            )
        total = match.price_ngn * quantity
        if total != expected_amount:
            raise PriceChanged(current_amount=total)

        meta: dict = {
            "service_id": service_id,
            "exam":       exam,
            "provider":   EDUCATION_PROVIDER_LABELS[service_id],
            "phone":      phone,
            "plan_code":  variation_code,
            "plan_name":  match.name,
            "quantity":   quantity,
        }
        if validation is not None:
            meta["profile_id"] = validation.profile_id
            meta["customer_name"] = validation.customer_name
        return await self._execute_bill(
            user_id=user_id,
            tx_type=TransactionType.education,
            amount=total,
            meta=meta,
            provider_fn=lambda req_id: self._provider.purchase_education(
                request_id=req_id,
                service_id=service_id,
                variation_code=variation_code,
                quantity=quantity,
                phone=phone,
                amount_ngn=total,
                profile_id=profile_id,
            ),
        )

    async def purchase_gift_card(
        self,
        *,
        user: User,
        product_id: int,
        country_code: str,
        amount: Decimal,
        quantity: int,
        expected_amount: Decimal,
    ) -> BillResult:
        """Buy gift cards from Sogo with the wallet. Product, amount, live
        price and velocity limits are all checked BEFORE a transaction row
        exists. Codes arrive later (webhook / reconcile); this call only
        places the order and leaves the tx ``processing``."""
        from app.integrations.sogo.factory import select_sogo_client

        if not self._anchor().uses_anchor(user.id):
            self._guard_not_frozen(user.id)  # before any Sogo quote
        sogo = self._sogo or select_sogo_client()
        gc = GiftCardService(db=self._db, redis=self._redis, sogo=sogo)
        # Serialise per user so two concurrent purchases cannot both pass the
        # read-then-act velocity check. Fail closed: gift cards are a fraud target.
        lock_key = f"gift_card:purchase_lock:{user.id}"
        lock_token = uuid4().hex
        try:
            acquired = await self._redis.set(lock_key, lock_token, nx=True, ex=120)
        except RedisError as exc:
            log.error("gift card purchase lock unavailable: %s", type(exc).__name__)
            raise GiftCardLockUnavailable() from exc
        if not acquired:
            raise GiftCardPurchaseInProgress()
        try:
            return await self._purchase_gift_card_locked(
                gc=gc, sogo=sogo, user=user, product_id=product_id,
                country_code=country_code, amount=amount, quantity=quantity,
                expected_amount=expected_amount,
            )
        finally:
            try:
                await self._release_lock(lock_key, lock_token)
            except RedisError as exc:
                log.warning("gift card purchase lock release failed: %s", type(exc).__name__)

    async def _release_lock(self, key: str, token: str) -> None:
        """Atomic compare-and-delete (WATCH/MULTI): never frees another
        holder's lock, even if ours expired between the check and delete."""
        async with self._redis.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(key)
                if await pipe.get(key) == token:
                    pipe.multi()
                    pipe.delete(key)
                    await pipe.execute()
            except WatchError:
                pass

    async def _purchase_gift_card_locked(
        self,
        *,
        gc: GiftCardService,
        sogo,
        user: User,
        product_id: int,
        country_code: str,
        amount: Decimal,
        quantity: int,
        expected_amount: Decimal,
    ) -> BillResult:
        product = await gc.get_product(product_id, country_code)
        # Cheap limits first (account age, daily count, already over the daily
        # amount) so a blocked user never costs a live Sogo calculate.
        gc.check_velocity(user, Decimal("0.00"))
        price = await gc.quote(product_id, country_code, amount, quantity, live=True)
        if price.total != expected_amount:
            raise PriceChanged(current_amount=price.total)
        gc.check_velocity(user, price.total)

        country_name = country_code.upper()
        try:
            for c in await gc.list_countries():
                if c.code.upper() == country_code.upper():
                    country_name = c.name
                    break
        except (SogoTemporaryError, SogoPermanentError):
            pass  # cosmetic only; fall back to the code

        total, fee = price.total, price.fee
        provider_cost = total - fee
        meta: dict = {
            "service_id": "gift_card",
            "provider": "sogo",
            "product_id": product.id,
            "brand": product.brand,
            "product_name": product.name,
            "country_code": country_code.upper(),
            "country_name": country_name,
            "currency": product.currency,
            "face_amount": str(amount.quantize(Decimal("0.01"))),
            "quantity": quantity,
            "unit_price_ngn": str(price.unit_price_ngn),
            "logo_url": product.logo_url,
            "redeem_instructions": product.redeem_instructions,
        }

        async def _provider_fn(reference: str) -> BillPurchaseResponse:
            key = sogo_idempotency_key(reference)
            # Persist the key BEFORE the call: a crash mid-call must leave
            # it findable for the webhook and reconcile.
            row = self._db.execute(
                select(Transaction).where(Transaction.reference == reference)
            ).scalar_one()
            row.meta = {**(row.meta or {}), "sogo_idempotency_key": key}
            self._db.commit()
            try:
                stx = await sogo.buy(
                    product_id=product_id,
                    amount=amount,
                    quantity=quantity,
                    expected_amount_ngn=provider_cost,
                    idempotency_key=key,
                )
            except SogoPermanentError as exc:
                if exc.code == "insufficient_funds":
                    log.error("sogo float exhausted: buy refused insufficient_funds tx=%s", reference)
                raise ProviderPermanentFailure(f"sogo:{exc.code}") from exc
            except SogoTemporaryError as exc:
                raise ProviderTemporaryFailure(f"sogo:{exc.code}") from exc
            return BillPurchaseResponse(
                request_id=reference,
                transaction_id=stx.reference,
                status=BillDeliveryStatus.pending,
                code="sogo_processing",
                requested_amount_ngn=provider_cost,
                delivered_amount_ngn=Decimal("0.00"),
                description=f"sogo:{stx.status}",
                raw={"sogo_status": stx.status},
            )

        return await self._execute_bill(
            user_id=user.id,
            tx_type=TransactionType.gift_card,
            amount=total,
            fee=fee,
            meta=meta,
            provider_fn=_provider_fn,
        )

    async def purchase_betting(
        self,
        *,
        user: User,
        provider: str,
        account_id: str,
        amount: Decimal,
        expected_amount: Decimal,
    ) -> BillResult:
        """Fund a betting account from the wallet through Sogo. The operator,
        account (verified within the last 15 minutes), age, limits and total
        are all checked BEFORE a transaction row exists. Sogo's first answer is
        always ``processing``: this call places the order and the webhook (or
        the reconcile sweep) finishes it."""
        from app.integrations.sogo.factory import select_sogo_client

        if not self._anchor().uses_anchor(user.id):
            self._guard_not_frozen(user.id)  # before any Sogo call
        sogo = self._sogo or select_sogo_client()
        betting = BettingService(db=self._db, redis=self._redis, sogo=sogo)
        # Serialise per user: the limits are read-then-act. Fail closed, betting
        # is a cash-out route.
        lock_key = f"betting:purchase_lock:{user.id}"
        lock_token = uuid4().hex
        try:
            acquired = await self._redis.set(lock_key, lock_token, nx=True, ex=120)
        except RedisError as exc:
            log.error("betting purchase lock unavailable: %s", type(exc).__name__)
            raise BettingLockUnavailable() from exc
        if not acquired:
            raise BettingPurchaseInProgress()
        try:
            return await self._purchase_betting_locked(
                betting=betting,
                sogo=sogo,
                user=user,
                provider=provider,
                account_id=account_id,
                amount=amount,
                expected_amount=expected_amount,
            )
        finally:
            try:
                await self._release_lock(lock_key, lock_token)
            except RedisError as exc:
                log.warning("betting purchase lock release failed: %s", type(exc).__name__)

    async def _purchase_betting_locked(
        self,
        *,
        betting: BettingService,
        sogo,
        user: User,
        provider: str,
        account_id: str,
        amount: Decimal,
        expected_amount: Decimal,
    ) -> BillResult:
        op = betting.require_provider(provider)
        verified = await betting.require_verified(user, op.slug, account_id)
        fee = settings.BETTING_FEE_NGN
        total = amount + fee
        if total != expected_amount:
            raise PriceChanged(current_amount=total)
        betting.check_limits(user, amount, total, min_amount=verified.min_amount)

        fp = account_fingerprint(op.slug, verified.account_id)
        meta: dict = {
            "service_id": "betting",
            "provider": "sogo",
            "bet_provider": op.slug,
            "bet_provider_label": op.name,
            "account_id": verified.account_id,
            "account_id_masked": mask_account_id(verified.account_id),
            "account_name": verified.account_name,
            "account_fp": fp,
        }
        others = betting.other_funders_of(user, fp)
        if others + 1 >= SHARED_ACCOUNT_THRESHOLD:
            # Flag, never block (AML): one betting account funded by many users.
            meta["aml_flags"] = ["shared_betting_account"]
            log.error(
                "aml_flag shared_betting_account provider=%s distinct_funders=%d user=%s",
                op.slug,
                others + 1,
                user.id,
            )

        async def _provider_fn(reference: str) -> BillPurchaseResponse:
            key = sogo_idempotency_key(reference)
            # Persist the key BEFORE the call: a crash mid-call must leave it
            # findable for the webhook and the reconcile sweep.
            row = self._db.execute(
                select(Transaction).where(Transaction.reference == reference)
            ).scalar_one()
            row.meta = {**(row.meta or {}), "sogo_idempotency_key": key}
            self._db.commit()
            try:
                stx = await sogo.bet_fund(
                    provider=op.slug,
                    account_id=verified.account_id,
                    amount=amount,
                    idempotency_key=key,
                )
            except SogoPermanentError as exc:
                if exc.code == "insufficient_funds":
                    log.error(
                        "sogo float exhausted: bet_fund refused insufficient_funds tx=%s",
                        reference,
                    )
                raise ProviderPermanentFailure(f"sogo:{exc.code}") from exc
            except SogoTemporaryError as exc:
                raise ProviderTemporaryFailure(f"sogo:{exc.code}") from exc
            return BillPurchaseResponse(
                request_id=reference,
                transaction_id=stx.reference,
                status=BillDeliveryStatus.pending,
                code="sogo_processing",
                requested_amount_ngn=amount,
                delivered_amount_ngn=Decimal("0.00"),
                description=f"sogo:{stx.status}",
                raw={"sogo_status": stx.status},
            )

        return await self._execute_bill(
            user_id=user.id,
            tx_type=TransactionType.betting_funding,
            amount=total,
            fee=fee,
            meta=meta,
            provider_fn=_provider_fn,
        )

    async def purchase_epin(
        self,
        *,
        user: User,
        network: str,
        denomination: int,
        quantity: int,
        expected_amount: Decimal,
    ) -> BillResult:
        """Buy recharge card packs (airtime ePIN) from the wallet through Sogo.
        Face value, no fee. Stock is checked live BEFORE any row or debit;
        limits run inside the per-user lock. Sogo's first answer is
        ``processing``: the webhook (or the sweep) finishes the order and the
        pack images are sealed into ``epin_packs``, never into ``tx.meta``."""
        from app.integrations.sogo.factory import select_sogo_client

        order = build_order(network, denomination, quantity)  # InvalidEpinRequest
        try:
            seal_bytes(b"preflight", owner="preflight")
        except ItemCryptoNotConfigured:
            # Cards we cannot seal must never be bought: refuse before any debit.
            log.error("epin purchase refused: item encryption key not configured")
            raise EpinProviderUnavailable() from None
        if not self._anchor().uses_anchor(user.id):
            self._guard_not_frozen(user.id)  # before any Sogo call
        sogo = self._sogo or select_sogo_client()
        epin = EpinService(db=self._db, redis=self._redis, sogo=sogo)
        lock_key = f"epin:purchase_lock:{user.id}"
        lock_token = uuid4().hex
        try:
            acquired = await self._redis.set(lock_key, lock_token, nx=True, ex=120)
        except RedisError as exc:
            log.error("epin purchase lock unavailable: %s", type(exc).__name__)
            raise EpinLockUnavailable() from exc
        if not acquired:
            raise EpinPurchaseInProgress()
        try:
            if order.total != expected_amount:
                raise PriceChanged(current_amount=order.total)
            await epin.require_in_stock(order)
            epin.check_limits(user, order.total)
            return await self._execute_bill(
                user_id=user.id,
                tx_type=TransactionType.epin,
                amount=order.total,
                fee=Decimal("0"),
                meta={
                    "service_id": "epin",
                    "provider": "sogo",
                    "network": order.network,
                    "network_name": order.network_name,
                    "denomination": order.denomination,
                    "quantity": order.quantity,
                    "pieces_per_pack": 10,
                    "title": order.title,
                },
                provider_fn=lambda reference: self._epin_provider_call(sogo, order, reference),
            )
        finally:
            try:
                await self._release_lock(lock_key, lock_token)
            except RedisError as exc:
                log.warning("epin purchase lock release failed: %s", type(exc).__name__)

    async def _epin_provider_call(self, sogo, order, reference: str) -> BillPurchaseResponse:
        key = sogo_idempotency_key(reference)
        # Persist the key BEFORE the call: a crash mid-call must leave it
        # findable for the webhook and the reconcile sweep.
        row = self._db.execute(
            select(Transaction).where(Transaction.reference == reference)
        ).scalar_one()
        row.meta = {**(row.meta or {}), "sogo_idempotency_key": key}
        self._db.commit()
        try:
            stx = await sogo.epin_buy(
                network=order.sogo_network,
                denomination=order.denomination,
                quantity=order.quantity,
                idempotency_key=key,
            )
        except SogoPermanentError as exc:
            if exc.code == "insufficient_funds":
                log.error("sogo float exhausted: epin_buy refused insufficient_funds tx=%s", reference)
            raise ProviderPermanentFailure(f"sogo:{exc.code}") from exc
        except SogoTemporaryError as exc:
            raise ProviderTemporaryFailure(f"sogo:{exc.code}") from exc
        if stx.epin_cards:
            await self._seal_sync_packs(sogo, reference, stx.epin_cards)
        return BillPurchaseResponse(
            request_id=reference,
            transaction_id=stx.reference,
            status=BillDeliveryStatus.pending,
            code="sogo_processing",
            requested_amount_ngn=order.total,
            delivered_amount_ngn=Decimal("0.00"),
            description=f"sogo:{stx.status}",
            raw={"sogo_status": stx.status},  # never the cards
        )

    async def _seal_sync_packs(self, sogo, reference: str, cards: list[dict]) -> None:
        """Best effort: Sogo may hand the cards back with the order. The order
        exists at Sogo already, so a fault here must never fail or refund it;
        anything missed is fetched later by the pack task. Logs no bytes."""
        try:
            row = self._db.execute(
                select(Transaction).where(Transaction.reference == reference)
            ).scalar_one()
            store = EpinPackStore(self._db)
            for idx, card in enumerate(cards):
                img = await sogo.epin_image(card)
                if img is not None:
                    store.store_pack(row, card, idx, img[0], img[1])
            self._db.commit()
        except Exception as exc:  # noqa: BLE001
            self._db.rollback()
            log.warning("epin: sealing sync packs failed tx=%s err=%s", reference, type(exc).__name__)

    # ── Orchestration internals ─────────────────────────────────────────

    def _anchor(self) -> AnchorMoneyService:
        """The Anchor money service. Injected by the API dependency; built
        lazily for every other caller so no purchase can skip the Anchor
        routing check."""
        if self._anchor_money is None:
            from app.integrations.anchor.factory import select_anchor_client
            self._anchor_money = AnchorMoneyService(
                self._db, select_anchor_client(), self._redis
            )
        anchor: AnchorMoneyService = self._anchor_money
        return anchor

    async def _debit_anchor(
        self, anchor: AnchorMoneyService, tx: Transaction
    ) -> BillResult | None:
        """Anchor wallets: book transfer user -> Master BEFORE the provider.
        Returns None when the debit completed (continue to the provider), a
        pending placeholder when the outcome is unknown (the provider is
        never called), and raises the mapped error when it failed. The
        money service has already failed and committed the tx in every
        failure case, so nothing more is written here."""
        debit = await anchor.debit_for_purchase(tx)
        if debit.outcome is DebitOutcome.completed:
            return None
        if debit.outcome is DebitOutcome.unknown:
            return BillResult(
                tx=tx, response=_placeholder_pending(tx.reference, Decimal(tx.amount))
            )
        if debit.code == CODE_INSUFFICIENT:
            raise InsufficientBalance()
        if debit.code == CODE_FROZEN:
            raise AccountFrozen()
        if debit.code == CODE_DECLINED:
            raise PaymentDeclined()
        raise PaymentsUnavailable()

    def _guard_not_frozen(self, user_id: UUID) -> None:
        """L12: after the public switch a wallet still on Paystack cannot spend
        (403 BVN_REQUIRED, or 409 BALANCE_MOVING when the user's account is
        already opening). Refused before any tx row, quote or provider call."""
        if public_switch_on(self._db):
            if balance_moving(self._db, user_id):
                raise BalanceMoving()
            raise WalletFrozenUntilBvn()

    async def _execute_bill(
        self,
        *,
        user_id: UUID,
        tx_type: TransactionType,
        amount: Decimal,
        meta: dict,
        provider_fn: Callable[[str], Awaitable[BillPurchaseResponse]],
        fee: Decimal = Decimal("0.00"),
    ) -> BillResult:
        # Anchor wallets (L1): kill switch / flag off stops the purchase before
        # any tx row or money exists (503 PAYMENTS_UNAVAILABLE).
        anchor = self._anchor()
        on_anchor = anchor.uses_anchor(user_id)
        if not on_anchor:
            self._guard_not_frozen(user_id)
        if on_anchor:
            owner = self._db.get(User, user_id)
            if owner is None:
                raise PaymentsUnavailable("unknown user")
            anchor.guard_enabled(owner)

        # AML 6b: the transaction gate runs before the tx row exists, so a
        # held purchase leaves nothing behind (no row, no debit). Stored
        # restrictions and wallet holds stay with the spend lock and the
        # available-balance checks of the debit itself.
        TransactionGate(self._db).enforce(
            user_id=user_id, rail=tx_type.value, amount=amount,
            counterparty_key=facts.bill_key(tx_type, meta),
            # The watch list matches a listed phone on airtime and data.
            counterparty_phone=(meta or {}).get("phone"),
        )

        # 1. Create the tx (pending). Commits immediately. ``amount`` is the
        # full debit; ``fee`` is the part of it the provider never sees.
        tx = self._tx.create(
            user_id=user_id, type=tx_type, amount=amount, fee=fee, meta=meta
        )
        if self.on_tx_created is not None:
            try:
                await self.on_tx_created(tx.reference)
            except Exception as exc:  # noqa: BLE001 - never block a purchase
                log.warning("on_tx_created hook failed tx=%s err=%s", tx.reference, exc)

        if on_anchor:
            # Spend lock, mirror pre-check, per-user lock and the book transfer
            # all live in debit_for_purchase (L5); a completed debit leaves the
            # tx ``processing`` with its Payment row already written.
            early = await self._debit_anchor(anchor, tx)
            if early is not None:
                return early
        else:
            # Spend-lock gate: over-cap landed money never blocks inbound credit,
            # but every outbound move is refused until the next KYC upgrade clears
            # the lock. Checked before the debit so no money moves. The tx stays
            # pending with an audit reason so ops can see why we stopped.
            try:
                self._wallet.raise_if_spend_locked(user_id=user_id)
            except WalletSpendLocked:
                self._tx.transition(
                    tx, to_status=TransactionStatus.failed,
                    reason="wallet_spend_locked_before_provider",
                )
                raise

            # 2. Debit wallet. Atomic + row-locked. Raises InsufficientBalance.
            try:
                self._wallet.debit(
                    user_id=user_id, amount=amount, paystack_rail_only=True, respect_holds=True
                )
            except WalletSpendLocked:
                # Lost a race with the balance migration after the gate above.
                self._tx.transition(
                    tx, to_status=TransactionStatus.failed,
                    reason="wallet_spend_locked_before_provider",
                )
                raise
            except InsufficientBalance:
                # Mark the tx failed with an audit reason so ops can see why
                # we never called the provider.
                self._tx.transition(
                    tx, to_status=TransactionStatus.failed,
                    reason="insufficient_balance_before_provider",
                )
                raise

            # 3. Record the wallet-debit Payment row (mirror of Sprint 2's
            #    Paystack Payment rows — single source of truth for "where did
            #    money move?"). provider="wallet", provider_reference=tx.reference.
            self._db.add(Payment(
                transaction_id=tx.id,
                provider="wallet",
                provider_reference=tx.reference,
                status=PaymentStatus.success,
            ))
            self._tx.transition(
                tx, to_status=TransactionStatus.processing,
                reason="wallet_debit",
            )

        # 4. Call the provider.
        permanent_err: ProviderPermanentFailure | None = None
        result: BillPurchaseResponse | None = None
        try:
            result = await provider_fn(tx.reference)
        except ProviderTemporaryFailure as exc:
            # Network / 5xx / timeout. We don't know whether VTPass received
            # the request — leave tx in processing; the reconcile worker
            # will requery. The wallet debit stays put so the user can't
            # double-spend. If reconcile's requery keeps reporting "not
            # found" past its grace window, it refunds.
            log.warning(
                "bill provider transient failure tx=%s err=%s",
                tx.reference, exc,
            )
            return BillResult(
                tx=tx,
                response=_placeholder_pending(tx.reference, amount),
            )
        except ProviderPermanentFailure as exc:
            # 4xx / bad request / unknown variation — provider will never
            # deliver. We'll transition + refund after the row-lock step
            # below so a concurrent webhook doesn't trip InvalidStateTransition.
            log.warning(
                "bill provider permanent failure tx=%s err=%s",
                tx.reference, exc,
            )
            permanent_err = exc

        # 5. Re-fetch the tx with a row-lock. While we were awaiting the
        #    provider, the VTPass webhook or reconcile worker may have
        #    finalized this tx — applying state changes blind would race
        #    with them and either double-refund or raise InvalidStateTransition.
        #    Guard: if the tx is already terminal, the concurrent finalizer
        #    owns the outcome; we return their state. This is S3C-P2.
        #
        #    Sprint 4 B29 (B-I2 follow-up): `expire` + `populate_existing`
        #    force SQLAlchemy to read fresh DB state into the identity map
        #    rather than returning the cached instance. Without this, a
        #    webhook handler running on a separate Session can commit
        #    meta updates (e.g. `vtpass_transaction_id`) between
        #    _execute_bill's initial insert and this re-fetch, and
        #    `apply_provider_result`'s subsequent `tx.meta = {...}`
        #    merge would clobber them using the cached tx.meta. The row
        #    lock alone isn't enough — the ORM cache bypasses the lock
        #    at the attribute level.
        self._db.expire(tx)
        locked_tx = self._db.execute(
            select(Transaction)
            .where(Transaction.id == tx.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()
        if locked_tx.status in _TX_FINAL_STATES:
            log.info(
                "bill sync: tx %s finalized concurrently (status=%s); "
                "skipping apply",
                locked_tx.reference, locked_tx.status.value,
            )
            if result is not None and result.status == BillDeliveryStatus.delivered:
                # A concurrent finalizer flagged the delivery without
                # items; we hold them, so keep them (never discard PINs).
                _persist_delivered_items(
                    locked_tx, result,
                    partial=result.delivered_amount_ngn < amount - locked_tx.fee,
                    backfill=True,
                )
                if "delivered_items" in (locked_tx.meta or {}):
                    self._db.commit()
            placeholder = (
                result
                if result is not None
                else _placeholder_failed(
                    locked_tx.reference, amount,
                    description=str(permanent_err or "concurrent finalization"),
                )
            )
            return BillResult(tx=locked_tx, response=placeholder)

        # 6. Apply. Permanent failure has its own path (refund + transition);
        #    everything else goes through apply_provider_result.
        if permanent_err is not None:
            self._tx.transition(
                locked_tx, to_status=TransactionStatus.failed,
                reason=f"provider_permanent_failure: {permanent_err}",
            )
            deferred = self._refund_and_credit(
                locked_tx, amount=amount,
                reason=f"provider_permanent_failure: {permanent_err}",
            )
            if not deferred:
                _safe_notify_failure_refund(
                    db=self._db, tx=locked_tx, amount=amount,
                    reason=_CUSTOMER_FAILURE_REASON,
                )
            return BillResult(
                tx=locked_tx,
                response=_placeholder_failed(
                    locked_tx.reference, amount, description=str(permanent_err),
                ),
            )

        assert result is not None  # narrowed by the except branches above
        applied = self.apply_provider_result(tx=locked_tx, amount=amount, result=result)
        # The pending path only flushes; persist it and release the row lock.
        self._db.commit()
        return applied

    def apply_provider_result(
        self, *, tx: Transaction, amount: Decimal, result: BillPurchaseResponse
    ) -> BillResult:
        """Apply a provider result (either from the synchronous purchase
        path or from the /webhooks/vtpass handler) to the tx state.

        Assumes the caller has already verified the tx is not yet in a
        terminal state — calling this on an already-final tx raises
        InvalidStateTransition via TransactionService.transition."""
        if tx.type in SOGO_TX_TYPES and result.status != BillDeliveryStatus.pending:
            # Sogo outcomes only arrive through the Sogo finalisers
            # (Sogo webhook / reconcile / admin). A generic provider result must
            # never finalise a Sogo tx (gift card, betting, ePIN).
            tx.meta = {**(tx.meta or {}), "needs_ops_review": True}
            self._db.commit()
            log.error(
                "gift card: non-Sogo provider result ignored tx=%s status=%s",
                tx.reference, result.status.value,
            )
            return BillResult(tx=tx, response=result)
        if (
            tx.type is TransactionType.international_airtime
            and result.status == BillDeliveryStatus.delivered
        ):
            result = _intl_full_delivery(tx, amount, result)
        if result.status == BillDeliveryStatus.delivered:
            # The provider only ever sees the amount net of our fee.
            provider_amount = amount - tx.fee
            # Persist PINs / vouchers first, under the caller's row lock:
            # the partial path's refund credit commits (releasing the
            # lock), so a later meta write would race other writers. The
            # items ride that commit or the success transition's.
            _persist_delivered_items(
                tx, result, partial=result.delivered_amount_ngn < provider_amount,
            )
            _persist_electricity_token(tx, result)
            _record_provider_commission(tx, result)
            if result.delivered_amount_ngn < provider_amount:
                # Partial — refund the difference and annotate the tx.
                shortfall = provider_amount - result.delivered_amount_ngn
                self._refund_and_credit(
                    tx, amount=shortfall,
                    reason="partial_delivery_shortfall",
                )
                tx.meta = {
                    **(tx.meta or {}),
                    "partial_delivery":     True,
                    "delivered_amount_ngn": str(result.delivered_amount_ngn),
                    "shortfall_ngn":        str(shortfall),
                    "vtpass_transaction_id": result.transaction_id,
                }
            else:
                if result.delivered_amount_ngn > provider_amount:
                    # Over-delivery. VTPass shouldn't do this in practice,
                    # but no schema bound prevents it, and no existing
                    # sanity check was in place. Log at ERROR so ops
                    # sees it — the user has been credited more airtime
                    # than they paid for, and we want a concrete trail
                    # to chase. S3C-M4. (We DO still honor it — failing
                    # the tx here would be worse UX.)
                    log.error(
                        "over-delivery from provider tx=%s requested=%s delivered=%s",
                        tx.reference, provider_amount, result.delivered_amount_ngn,
                    )
                tx.meta = {
                    **(tx.meta or {}),
                    "vtpass_transaction_id": result.transaction_id,
                }
            self._tx.transition(
                tx, to_status=TransactionStatus.success,
                reason="provider_delivered",
                context={"code": result.code},
            )
            try:
                _notify_bill_success(
                    db=self._db, tx=tx, amount=amount, result=result,
                )
            except Exception as exc:  # noqa: BLE001
                # The purchase is delivered and committed; a broker or
                # template fault must not turn it into a 500 (the client
                # would retry a paid purchase). Reference only: the
                # context can hold a voucher.
                log.error(
                    "notify: success dispatch failed tx=%s err=%s",
                    tx.reference, type(exc).__name__,
                )
            # Sprint 5b: fire the referral credit pipeline for this user's
            # first qualifying paid tx (≥ REFERRAL_MIN_TX_AMOUNT_NAIRA).
            # The threshold guard lives at the call site so a sub-threshold
            # tx is a true no-op — no referrals-table touch, no Settings read
            # for the cap path. attempt_credit itself is idempotent on the
            # referee_user_id row (status != pending → early return).
            _maybe_credit_referral(db=self._db, tx=tx, amount=amount)
            # Earn (plan 8, C2): put this bill's cashback in the user's pot.
            # After the success commit, best effort, idempotent per bill.
            _maybe_accrue_cashback(db=self._db, tx=tx)
            return BillResult(tx=tx, response=result)

        if tx.type in SOGO_TX_TYPES and result.status == BillDeliveryStatus.pending:
            # Sogo accepted the order. Money is held; the webhook or the
            # gift card reconcile owns completion. Every Sogo status maps to
            # pending here; other statuses are delegated in a later task.
            tx.meta = {
                **(tx.meta or {}),
                "sogo_reference": result.transaction_id,
                "sogo_acknowledged": True,
                "sogo_status": (result.raw or {}).get("sogo_status", "processing"),
            }
            self._db.flush()
            return BillResult(tx=tx, response=result)

        if result.status == BillDeliveryStatus.pending:
            # Provider accepted but upstream telco hasn't confirmed.
            # Reconcile worker owns the final transition. Remember that VTPass
            # acknowledged the purchase: a 015 can't be believed after that.
            if result.code in IN_PROGRESS_CODES and not (tx.meta or {}).get(
                "vtpass_acknowledged"
            ):
                tx.meta = {**(tx.meta or {}), "vtpass_acknowledged": True}
                self._db.flush()
            return BillResult(tx=tx, response=result)

        # FAILED
        deferred = self._refund_and_credit(
            tx, amount=amount,
            reason=f"provider_failed_code_{result.code}",
        )
        self._tx.transition(
            tx, to_status=TransactionStatus.failed,
            reason=f"provider_failed_code_{result.code}",
            context={"description": result.description},
        )
        if not deferred:
            _safe_notify_failure_refund(
                db=self._db, tx=tx, amount=amount, reason=_CUSTOMER_FAILURE_REASON,
            )
        return BillResult(tx=tx, response=result)

    def _refund_and_credit(
        self, tx: Transaction, *, amount: Decimal, reason: str
    ) -> bool:
        """Create a refund tx and credit the wallet with that amount.

        Safe against repeated invocation: ``create_refund`` is idempotent
        by ``original_tx.reference`` and returns ``(refund, was_created)``.
        We credit only when the refund row is freshly minted, so two
        concurrent callers with the same reason (e.g. sync-purchase and
        webhook racing on the same failed tx) can't double-credit — an
        earlier heuristic that inferred "freshness" from the event list
        was fragile; see S3C-P1 commit.

        Routing follows the wallet provider (``refund_router``): an Anchor
        wallet gets a ``processing`` refund + a staged Master -> user book
        transfer, credited and pushed by ``AnchorMoneyService.settle``.
        Returns True when the credit is deferred that way, so the caller
        skips the failure-time "back in your wallet" push."""
        return credit_refund_ex(
            self._db, original_tx=tx, amount=amount, reason=reason,
            tx_svc=self._tx, wallet_svc=self._wallet,
        ).deferred


def _intl_charge(
    variation: IntlVariation, foreign_amount: Decimal | None
) -> tuple[Decimal, Decimal]:
    """Return (foreign units sent to VTPass, naira charged to the user)."""
    if variation.fixed:
        assert variation.foreign_amount is not None
        assert variation.charged_amount_ngn is not None
        return variation.foreign_amount, variation.charged_amount_ngn
    assert variation.rate is not None
    assert variation.min_amount is not None
    assert variation.max_amount is not None
    if (
        foreign_amount is None
        or not variation.min_amount <= foreign_amount <= variation.max_amount
    ):
        raise InvalidIntlAmount(
            min_amount=variation.min_amount, max_amount=variation.max_amount,
        )
    charge = (variation.rate * foreign_amount).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP,
    )
    return foreign_amount.quantize(Decimal("0.01")), charge


def _intl_full_delivery(
    tx: Transaction, amount: Decimal, result: BillPurchaseResponse
) -> BillPurchaseResponse:
    """VTPass echoes the ``amount`` it was sent as the delivered amount, and
    that is foreign units, not naira, so the partial-delivery comparison
    would refund almost the whole charge. Top-up is all or nothing: treat
    delivered as delivered in full and keep VTPass's figures for audit.

    It is unproven that live VTPass reads ``amount`` as foreign units. If its
    figures do not fit the charge, alert ops and flag the tx. Never refund
    automatically: the airtime may have arrived."""
    meta = tx.meta or {}
    raw = result.raw if isinstance(result.raw, dict) else {}
    content = raw.get("content")
    details = (content.get("transactions") or {}) if isinstance(content, dict) else {}
    # Requery rounds `amount` (2.5 came back as 3) but keeps `unit_price`.
    reported = _safe_amount(details.get("unit_price"))
    if reported is None:
        reported = result.delivered_amount_ngn
    vtpass_debit = _safe_amount(details.get("total_amount"))

    audit: dict = {"provider_reported_amount": str(reported.quantize(Decimal("0.01")))}
    if vtpass_debit is not None:
        audit["provider_total_amount"] = str(vtpass_debit)
    if raw.get("Amount"):
        audit["provider_amount_label"] = str(raw["Amount"])
    foreign = _safe_amount(meta.get("foreign_amount"))
    if reported not in (foreign, amount) or (
        vtpass_debit is not None and vtpass_debit < amount / 2
    ):
        audit["delivery_amount_mismatch"] = True
        log.error(
            "intl airtime amount mismatch tx=%s charged=%s foreign=%s reported=%s vtpass_debit=%s",
            tx.reference, amount, foreign, reported, vtpass_debit,
        )
    tx.meta = {**meta, **audit}
    return result.model_copy(update={"delivered_amount_ngn": amount})


def _safe_amount(value: object) -> Decimal | None:
    """Decimal from a VTPass figure, or None when absent or not a number."""
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _record_provider_commission(tx: Transaction, result: BillPurchaseResponse) -> None:
    """Keep VTPass's commission rate for this bill in ``tx.meta`` so the Earn
    engine can later cap cashback at a share of what we really earn.

    Stores the rate and rate type and computes our own amount (percent of the
    delivered amount, or the flat figure), because the amount VTPass reports
    differs between the pay answer and the requery answer. The first rate wins:
    a later requery never rewrites it. Bookkeeping only, no money moves."""
    if result.commission_rate is None or result.commission_rate_type is None:
        return
    if (tx.meta or {}).get("provider_commission"):
        return
    rate = result.commission_rate
    if result.commission_rate_type == "percent":
        amount = result.delivered_amount_ngn * rate / Decimal("100")
    else:
        amount = rate
    tx.meta = {
        **(tx.meta or {}),
        "provider_commission": {
            "rate": str(rate),
            "rate_type": result.commission_rate_type,
            "computed_amount": str(amount.quantize(Decimal("0.01"), rounding=ROUND_DOWN)),
        },
    }


def _persist_electricity_token(tx: Transaction, result: BillPurchaseResponse) -> None:
    """Store the meter token + kWh units on ``tx.meta`` for electricity.

    The sync purchase writes them in its own post-processor; a purchase that
    came back pending and is finalised by the webhook / requery / reconcile
    lands here, which used to write neither. First write wins: a value
    already on the row is never replaced (a later requery carries the same
    token). Runs under the caller's tx row lock, reassigns ``tx.meta`` as a
    new dict, and never logs the token."""
    if tx.type is not TransactionType.electricity or tx.status in _TX_FINAL_STATES:
        return
    meta = tx.meta or {}
    token, units = extract_electricity_token_units(result.raw or {})
    update: dict[str, str] = {}
    if token and not meta.get("token"):
        update["token"] = token
    if units and not meta.get("units"):
        update["units"] = units
    if update:
        tx.meta = {**meta, **update}


def _persist_delivered_items(
    tx: Transaction,
    result: BillPurchaseResponse,
    *,
    partial: bool = False,
    backfill: bool = False,
) -> None:
    """Store the provider's PINs / tokens / vouchers on ``tx.meta``.

    First write wins: a requery or webhook that lands later carries the
    same codes and must never replace what the user already saw. Runs
    under the caller's tx row lock (webhook, reconcile and sync purchase
    all lock the row before ``apply_provider_result``). Reassigns
    ``tx.meta`` as a new dict, like the surrounding meta writes. Logs the
    reference only, never an item value.

    ``partial``: the user was already refunded for the shortfall, so
    ``items_short`` is not flagged. ``backfill``: sync path found the tx
    finalized with ``delivery_issue`` set and no items; store the items
    we hold and clear the issue. Nothing changes if we hold none."""
    meta = tx.meta or {}
    service_id = str(meta.get("service_id", ""))
    if service_id not in DELIVERABLE_SERVICES or "delivered_items" in meta:
        return
    if backfill:
        if tx.status is not TransactionStatus.success or "delivery_issue" not in meta:
            return
        items = extract_delivered_items(service_id, result.raw or {})
        if items:
            tx.meta = {
                **{k: v for k, v in meta.items() if k != "delivery_issue"},
                "delivered_items": seal_items(items),
            }
        return
    if tx.status in _TX_FINAL_STATES:
        # Callers skip final txs; if one slips through a race, the
        # transition below decides the outcome, so don't write items.
        return
    items = extract_delivered_items(service_id, result.raw or {})
    try:
        quantity = int(meta.get("quantity", 1))
    except (TypeError, ValueError):
        quantity = 1
    update: dict = {}
    if items:
        update["delivered_items"] = seal_items(items)
    if not items:
        update["delivery_issue"] = "items_missing"
    elif len(items) < quantity and not partial:
        update["delivery_issue"] = "items_short"
    if "delivery_issue" in update:
        log.error(
            "delivered items %s tx=%s", update["delivery_issue"], tx.reference,
        )
    elif len(items) > quantity:
        # The user is charged for quantity; every item is still kept.
        log.warning(
            "delivered items above quantity tx=%s got=%d quantity=%d",
            tx.reference, len(items), quantity,
        )
    if update:
        tx.meta = {**meta, **update}


# ── Cashback hook (plan section 8, C2) ──────────────────────────────────


def _maybe_accrue_cashback(*, db: Session, tx: Transaction) -> None:
    """Accrue cashback for a bill that just succeeded. Never raises: the bill is
    final and committed, so an Earn fault must not turn it into a 500 (the
    client would retry a paid purchase). A missed accrual is logged with the
    reference so ops can replay it; ``accrue`` is idempotent."""
    from app.services.cashback_service import CashbackService  # noqa: PLC0415

    if not settings.CASHBACK_ENABLED:
        return
    try:
        CashbackService(db).accrue(tx)
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        log.error(
            "cashback: accrue failed tx=%s err=%s", tx.reference, type(exc).__name__,
        )


# ── Referral hook (Sprint 5b/B3) ────────────────────────────────────────


def _maybe_credit_referral(
    *, db: Session, tx: Transaction, amount: Decimal,
) -> None:
    """Fire the referral credit pipeline if this tx is a qualifying first
    paid tx for a referee.

    Threshold guard is at the call site (spec §5.3): sub-threshold txs
    don't even reach attempt_credit, so the referrals table is untouched
    and the cap-check paths never run. The referee must have a referrer
    on their user row; if not, this is a cheap user-row read and bail.

    Pushes (referral_credited / welcome_bonus) are routed through the
    notification Celery task so they go out post-commit, never on the
    sync request thread. A push failure (or AppSetting outage) never
    poisons the bill tx — the tx is already final by the time this
    helper runs.

    Imported lazily inside the function so the bill_service module
    doesn't pull AppSettingService + ReferralService into the import
    graph for every callsite (Sprint 3 tests pre-date these modules)."""
    from app.db.models.user import User as _User  # noqa: PLC0415
    from app.services.app_setting_service import AppSettingService  # noqa: PLC0415
    from app.services.referral_service import ReferralService  # noqa: PLC0415
    from app.services.wallet_service import WalletService  # noqa: PLC0415

    try:
        # Cheap user-row read — bail before any settings query if the
        # referee was never attributed.
        referee = db.query(_User).filter(_User.id == tx.user_id).first()
        if referee is None or referee.referred_by_user_id is None:
            return

        settings_svc = AppSettingService(db=db, ttl_seconds=0)
        # Earn C4: with the handoff's transfer rule only, a bill no longer
        # qualifies a referral (the hourly Earn sweep credits on the transfer).
        trigger = (settings_svc.get_str("REFERRAL_TRIGGER", default="bill") or "bill").lower()
        if trigger == "transfer":
            return
        # Spec default is 1000; missing → assume the canonical default
        # rather than raising. ops can override mid-flight without redeploy.
        min_naira = settings_svc.get_decimal(
            "REFERRAL_MIN_TX_AMOUNT_NAIRA", default=Decimal("1000"),
        )
        if amount < min_naira:
            return

        ref_svc = ReferralService(
            db=db,
            wallet_svc=WalletService(db=db),
            settings_svc=settings_svc,
            push=_build_push_adapter(db),
        )
        ref_svc.attempt_credit(
            referee_user_id=referee.id,
            qualifying_tx_id=tx.id,
        )
    except Exception as exc:  # noqa: BLE001
        # Never let referral plumbing roll back a successful bill tx. The
        # tx is already committed and the wallet debit / provider success
        # are durable. Log loud so ops sees it; the sweeper retries
        # pending rows nightly so transient outages self-heal.
        log.warning(
            "referral credit hook failed tx=%s err=%s",
            tx.reference, exc,
        )


def _build_push_adapter(db: Session):
    """Build a ReferralService-compatible push adapter bound to the
    caller's db session. Reuses the request session for the email
    lookup so tests' dependency_overrides[get_db] take effect —
    opening a fresh SessionLocal would bypass the override and
    silently drop the push in test runs.

    ReferralService fires three event names (``referral_credited``,
    ``welcome_bonus``, ``referral_cap_blocked``). The first two map to
    NotificationEvent members of the same name; ``referral_cap_blocked``
    has no NotificationEvent yet (referrer-KYC-cap path) and is logged
    only for now — surfacing it as a push without an upgrade-CTA copy
    would be worse UX than silence."""
    from app.db.models.user import User as _User  # noqa: PLC0415
    from app.services.notification_service import NotificationEvent  # noqa: PLC0415
    from app.workers.tasks.notification_tasks import dispatch_delay  # noqa: PLC0415

    def _adapter(*, event: str, user_id, context: dict) -> None:
        try:
            evt = NotificationEvent(event)
        except ValueError:
            log.info("referral push: unmapped event %r — skipping", event)
            return
        user = db.query(_User).filter(_User.id == user_id).first()
        if user is None:
            return
        dispatch_delay(
            user_id=str(user.id),
            user_email=user.email,
            event=evt,
            context=context,
        )

    return _adapter


# ── Placeholder response builders for transient / permanent failure paths

def _label_key(tx: Transaction) -> str:
    """Key into the notification type labels: Showmax is stored as cable
    but must not read as "cable TV" in copy."""
    if (tx.meta or {}).get("service_id") == "showmax":
        return "showmax"
    return tx.type.value


def _notify_bill_success(
    *, db: Session, tx: Transaction, amount: Decimal, result: BillPurchaseResponse
) -> None:
    """Fire-and-forget email + push for a successful bill delivery.
    Inside a helper so the BillService happy-path reads clean, and so
    tests can patch this one symbol instead of the whole Celery task.

    Branches on ``tx.type``:
      * ``electricity`` dispatches the electricity_token_delivered event
        with token + units pulled from ``result.raw`` (the provider
        response is authoritative; ``raw`` is either the sync client's
        lifted keys or a webhook / requery envelope, and the token is
        stripped of VTPass's "Token : " label either way).
      * everything else dispatches the generic bill_success event.
    """
    from app.db.models.user import User
    from app.workers.tasks.notification_tasks import dispatch_delay

    user = db.query(User).filter(User.id == tx.user_id).first()
    if user is None:
        # Data-integrity violation: the Transaction's user_id FK can't
        # resolve. This should be unreachable (FK constraint); if we
        # hit it, something is seriously wrong (tests seeding directly
        # around ORM, race with user deletion, etc.). Promoting to
        # ERROR so ops sees it in alerting. S3C-M2.
        log.error(
            "notify: tx %s has no user row — FK violation? Skipping dispatch.",
            tx.reference,
        )
        return

    meta = tx.meta or {}
    when = tx.created_at.isoformat() if tx.created_at else ""

    if tx.type is TransactionType.electricity:
        from app.services.notification_service import (
            build_electricity_token_context,
        )
        raw = result.raw or {}
        token, units = extract_electricity_token_units(raw)
        token = token or ""
        # Skip electricity-specific dispatch when the provider came back
        # delivered but without a token (malformed upstream response).
        # Falling through to bill_success is better than a broken email.
        if token:
            ctx = build_electricity_token_context(
                token=token,
                units=units,
                service_id=str(meta.get("service_id", "")),
                meter_number=str(meta.get("meter_number", "")),
                amount=amount,
                reference=tx.reference,
                when=when,
                disco_label=str(meta.get("service_id", "")).replace("-", " ").title(),
            )
            dispatch_delay(
                user_id=str(tx.user_id), user_email=user.email,
                event=NotificationEvent.electricity_token_delivered,
                context=ctx,
            )
            return
        log.warning(
            "notify: electricity tx %s delivered without token — "
            "falling back to generic bill_success",
            tx.reference,
        )

    if tx.type is TransactionType.cable and meta.get("service_id") == "showmax":
        from app.services.notification_service import (
            build_showmax_voucher_context,
        )
        # The voucher comes from tx.meta["delivered_items"] (persisted by
        # apply_provider_result just before this runs). The email is the
        # only place it travels; notification_logs keeps event/channel only.
        voucher = next(
            (
                i["value"]
                for i in reveal_items(meta.get("delivered_items"))
                if i.get("kind") == "voucher" and not i.get("unavailable")
            ),
            None,
        )
        if voucher:
            ctx = build_showmax_voucher_context(
                voucher=voucher,
                plan_name=str(meta.get("plan_name", "")),
                amount=amount,
                reference=tx.reference,
                when=when,
            )
            dispatch_delay(
                user_id=str(tx.user_id),
                user_email=user.email if user.email_verified else "",
                event=NotificationEvent.showmax_voucher_delivered,
                context=ctx,
            )
            return
        log.warning(
            "notify: showmax tx %s delivered without voucher; "
            "falling back to generic bill_success",
            tx.reference,
        )
    elif tx.type is TransactionType.education:
        from app.services.notification_service import (
            build_education_pins_context,
        )
        # PINs come from tx.meta["delivered_items"]. They travel in the
        # email only, and only to a verified address: an empty address makes
        # the dispatcher skip the email, while the push (which never holds
        # the PINs) still says to open the app. No items: generic notice.
        items = [
            i for i in reveal_items(meta.get("delivered_items")) if not i.get("unavailable")
        ]
        if items:
            ctx = build_education_pins_context(
                items=items,
                plan_name=str(meta.get("plan_name", "")),
                quantity=int(meta.get("quantity", 1) or 1),
                amount=amount,
                reference=tx.reference,
                when=when,
            )
            dispatch_delay(
                user_id=str(tx.user_id),
                user_email=user.email if user.email_verified else "",
                event=NotificationEvent.education_pins_delivered,
                context=ctx,
            )
            return
        log.warning(
            "notify: education tx %s delivered without items; "
            "falling back to generic bill_success",
            tx.reference,
        )
    elif tx.type is TransactionType.cable:
        from app.services.notification_service import (
            build_cable_activated_context,
        )
        ctx = build_cable_activated_context(
            service_id=str(meta.get("service_id", "")),
            smartcard_number=str(meta.get("smartcard_number", "")),
            mode=str(meta.get("mode", "")),
            plan_code=str(meta.get("plan_code", "")),
            plan_name=str(meta.get("plan_name", "")),
            amount=amount,
            reference=tx.reference,
            when=when,
            provider_label=_CABLE_PROVIDER_LABELS.get(
                str(meta.get("service_id", "")),
                str(meta.get("service_id", "")).upper(),
            ),
        )
        dispatch_delay(
            user_id=str(tx.user_id), user_email=user.email,
            event=NotificationEvent.cable_activated, context=ctx,
        )
        return

    provider_amount = amount - tx.fee
    partial = result.delivered_amount_ngn < provider_amount
    ctx = build_bill_context(
        tx_type=_label_key(tx),
        amount=amount,
        destination=str(meta.get("phone") or meta.get("destination") or ""),
        reference=tx.reference,
        when=when,
        partial=partial,
        delivered_amount=result.delivered_amount_ngn if partial else None,
        shortfall=(provider_amount - result.delivered_amount_ngn) if partial else None,
    )
    dispatch_delay(
        user_id=str(tx.user_id), user_email=user.email,
        event=NotificationEvent.bill_success, context=ctx,
    )


def _safe_notify_failure_refund(
    *, db: Session, tx: Transaction, amount: Decimal, reason: str = ""
) -> None:
    """Refund already committed: a notification fault must never escape
    (the reconcile batch and the client would treat it as a failed
    purchase). Logs reference and exception type only."""
    try:
        _notify_bill_failure_refund(db=db, tx=tx, amount=amount, reason=reason)
    except Exception as exc:  # noqa: BLE001
        log.error(
            "notify: failure-refund dispatch failed tx=%s err=%s",
            tx.reference, type(exc).__name__,
        )


def _notify_bill_failure_refund(
    *, db: Session, tx: Transaction, amount: Decimal, reason: str = ""
) -> None:
    from app.db.models.user import User
    from app.workers.tasks.notification_tasks import dispatch_delay

    user = db.query(User).filter(User.id == tx.user_id).first()
    if user is None:
        log.error(
            "notify: tx %s has no user row — FK violation? Skipping dispatch.",
            tx.reference,
        )
        return

    meta = tx.meta or {}
    ctx = build_bill_context(
        tx_type=_label_key(tx),
        amount=amount,
        destination=str(meta.get("phone") or meta.get("destination") or ""),
        reference=tx.reference,
        when=tx.created_at.isoformat() if tx.created_at else "",
        partial=False,
    )
    # The failure template shows a reason line when present.
    ctx["reason"] = reason
    dispatch_delay(
        user_id=str(tx.user_id), user_email=user.email,
        event=NotificationEvent.bill_failure_refund, context=ctx,
    )


def _placeholder_pending(reference: str, amount: Decimal) -> BillPurchaseResponse:
    return BillPurchaseResponse(
        request_id=reference,
        transaction_id="",
        status=BillDeliveryStatus.pending,
        code="TIMP_TRANSIENT",
        requested_amount_ngn=amount,
        delivered_amount_ngn=Decimal("0.00"),
        description="Provider transient failure — awaiting reconcile",
        raw={"timp_placeholder": "transient"},
    )


def _placeholder_failed(
    reference: str, amount: Decimal, *, description: str = ""
) -> BillPurchaseResponse:
    return BillPurchaseResponse(
        request_id=reference,
        transaction_id="",
        status=BillDeliveryStatus.failed,
        code="TIMP_PERMANENT",
        requested_amount_ngn=amount,
        delivered_amount_ngn=Decimal("0.00"),
        description=description or "Provider rejected the request",
        raw={"timp_placeholder": "permanent"},
    )
