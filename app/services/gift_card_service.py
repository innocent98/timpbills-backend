"""Gift card catalogue, pricing and quotes (Sogo)."""

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation

from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.integrations.sogo.schemas import SogoCountry, SogoProduct
from app.services.delivered_items import parse_gift_card_codes, seal_items
from app.services.refund_router import credit_refund_ex

_CENT = Decimal("0.01")
COUNTRIES_KEY = "sogo:countries"
CATALOGUE_TTL = 600
QUOTE_TTL = 60

SOGO_IDEMPOTENCY_NAMESPACE = uuid.UUID("6f1d3c2a-9b7e-4c55-8a10-3e2f5d7b9c41")
_VELOCITY_STATUSES = (
    TransactionStatus.pending,
    TransactionStatus.processing,
    TransactionStatus.success,
)


GIFT_CARD_FAILURE_STATUSES = frozenset({"failed", "refunded", "cancelled"})
_FINAL_TX_STATES = frozenset(
    {
        TransactionStatus.success,
        TransactionStatus.failed,
        TransactionStatus.refund_pending,
        TransactionStatus.refunded,
        TransactionStatus.refund_failed,
    }
)


def normalise_sogo_status(status: str | None) -> str:
    """The one place Sogo status strings are case-folded."""
    return str(status or "").strip().lower()


def sogo_idempotency_key(reference: str) -> str:
    """Deterministic UUID for a tx reference, so a retry re-sends the same key."""
    return str(uuid.uuid5(SOGO_IDEMPOTENCY_NAMESPACE, reference))


class GiftCardProductNotFound(Exception):
    """Product absent from Sogo's catalogue or not on the allow list."""


class InvalidGiftCardAmount(Exception):
    """Face amount not offered by the product."""


class GiftCardPurchaseInProgress(Exception):
    """Another purchase by this user holds the per-user purchase lock."""


class GiftCardLockUnavailable(Exception):
    """Redis failed while taking the purchase lock; fail closed."""


class GiftCardLimitExceeded(Exception):
    """Velocity limit hit. ``reason``: per_tx | daily_amount | daily_count | account_age."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class GiftCardPrice:
    unit_price_ngn: Decimal
    cost_ngn: Decimal
    fee: Decimal
    total: Decimal


def _q(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def price_gift_card(
    unit_price_ngn: Decimal, quantity: int, markup_percent: Decimal
) -> GiftCardPrice:
    """Pure pricing: the markup fee rounds up to the kobo."""
    unit = _q(unit_price_ngn)
    cost = _q(unit * quantity)
    fee = (cost * markup_percent / Decimal("100")).quantize(_CENT, rounding=ROUND_CEILING)
    return GiftCardPrice(unit_price_ngn=unit, cost_ngn=cost, fee=fee, total=cost + fee)


class GiftCardService:
    def __init__(self, db: Session, redis: Redis, sogo) -> None:
        self._db = db
        self._redis = redis
        self._sogo = sogo

    async def _cache_get(self, key: str) -> str | None:
        try:
            return await self._redis.get(key)
        except RedisError as exc:
            log.warning("gift_card cache read failed: %s", exc)
            return None

    async def _cache_set(self, key: str, value: str, ttl: int) -> None:
        try:
            await self._redis.set(key, value, ex=ttl)
        except RedisError as exc:
            log.warning("gift_card cache write failed: %s", exc)

    async def list_countries(self) -> list[SogoCountry]:
        cached = await self._cache_get(COUNTRIES_KEY)
        countries: list[SogoCountry] | None = None
        if cached is not None:
            try:
                countries = [SogoCountry.model_validate(c) for c in json.loads(cached)]
            except (ValueError, TypeError, ValidationError):
                log.warning("gift_card countries cache unreadable; refetching")
        if countries is None:
            countries = await self._sogo.list_countries()
            if countries:
                await self._cache_set(
                    COUNTRIES_KEY,
                    json.dumps([c.model_dump(mode="json") for c in countries]),
                    CATALOGUE_TTL,
                )
        allowed = settings.gift_card_allowed_countries()
        if allowed:
            countries = [c for c in countries if c.code.upper() in allowed]
        return countries

    async def _catalogue(self, country_code: str) -> list[SogoProduct]:
        key = f"sogo:products:{country_code}"
        cached = await self._cache_get(key)
        if cached is not None:
            try:
                return [SogoProduct.model_validate(p) for p in json.loads(cached)]
            except (ValueError, TypeError, ValidationError):
                log.warning("gift_card catalogue cache unreadable; refetching")
        products = await self._sogo.list_products(country_code=country_code)
        if products:
            await self._cache_set(
                key, json.dumps([p.model_dump(mode="json") for p in products]), CATALOGUE_TTL
            )
        return list(products)

    async def list_products(
        self, country_code: str, search: str | None = None
    ) -> list[SogoProduct]:
        country = country_code.upper()
        allowed_countries = settings.gift_card_allowed_countries()
        if allowed_countries and country not in allowed_countries:
            return []
        products = await self._catalogue(country)
        allowed_ids = settings.gift_card_allowed_product_ids()
        if allowed_ids:
            products = [p for p in products if p.id in allowed_ids]
        if search:
            q = search.strip().lower()
            products = [p for p in products if q in p.name.lower() or q in p.brand.lower()]
        return products

    async def get_product(self, product_id: int, country_code: str) -> SogoProduct:
        for p in await self.list_products(country_code):
            if p.id == product_id:
                return p
        raise GiftCardProductNotFound(f"unknown gift card product {product_id}")

    @staticmethod
    def validate_amount(product: SogoProduct, amount: Decimal) -> None:
        exponent = amount.as_tuple().exponent
        if not isinstance(exponent, int) or exponent < -2:
            raise InvalidGiftCardAmount("Amount can have at most 2 decimal places.")
        if product.denomination_type == "fixed":
            if amount not in product.fixed_amounts:
                raise InvalidGiftCardAmount("This amount is not available for this gift card.")
            return
        lo, hi = product.min_amount, product.max_amount
        if amount <= 0 or (lo is not None and amount < lo) or (hi is not None and amount > hi):
            raise InvalidGiftCardAmount("This amount is outside the range for this gift card.")

    async def quote(
        self,
        product_id: int,
        country_code: str,
        amount: Decimal,
        quantity: int,
        *,
        live: bool,
    ) -> GiftCardPrice:
        """Price a purchase. ``live=True`` bypasses the 60 s quote cache (used
        by the buy path); the fresh value is still written back."""
        product = await self.get_product(product_id, country_code)
        self.validate_amount(product, amount)
        key = f"sogo:calc:{product_id}:{amount.normalize():f}:{quantity}"
        unit: Decimal | None = None
        if not live:
            cached = await self._cache_get(key)
            if cached is not None:
                try:
                    unit = Decimal(cached)
                except (InvalidOperation, ValueError, TypeError):
                    log.warning("gift_card quote cache unreadable; refetching")
        if unit is None:
            q = await self._sogo.calculate(product_id=product_id, amount=amount, quantity=quantity)
            unit = q.unit_price_ngn
            await self._cache_set(key, str(unit), QUOTE_TTL)
        return price_gift_card(unit, quantity, settings.GIFT_CARD_MARKUP_PERCENT)

    def check_velocity(self, user: User, total: Decimal) -> None:
        """Raise ``GiftCardLimitExceeded`` when this purchase breaks a limit.
        The 24 h window counts this user's gift card txs that are pending,
        processing or successful (failed and refunded ones free the headroom)."""
        if total > settings.GIFT_CARD_MAX_PER_TX_NGN:
            raise GiftCardLimitExceeded("per_tx")
        created = user.created_at
        if created is not None:
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            min_age = timedelta(hours=settings.GIFT_CARD_MIN_ACCOUNT_AGE_HOURS)
            if datetime.now(UTC) - created < min_age:
                raise GiftCardLimitExceeded("account_age")
        since = datetime.now(UTC) - timedelta(hours=24)
        spent, count = self._db.execute(
            select(func.coalesce(func.sum(Transaction.amount), 0), func.count(Transaction.id))
            .where(Transaction.user_id == user.id)
            .where(Transaction.type == TransactionType.gift_card)
            .where(Transaction.status.in_(_VELOCITY_STATUSES))
            .where(Transaction.created_at >= since)
        ).one()
        if count >= settings.GIFT_CARD_DAILY_MAX_COUNT:
            raise GiftCardLimitExceeded("daily_count")
        if Decimal(spent) + total > settings.GIFT_CARD_DAILY_LIMIT_NGN:
            raise GiftCardLimitExceeded("daily_amount")


# Every transaction type whose outcome comes from Sogo (webhook, reconcile,
# admin requery) and never from VTPass.
SOGO_TX_TYPES = (
    TransactionType.gift_card,
    TransactionType.betting_funding,
    TransactionType.epin,
)


def find_gift_card_tx(
    db: Session, *, idempotency_key: str | None, sogo_reference: str | None
) -> Transaction | None:
    """Find a gift card tx by ``meta.sogo_idempotency_key``, else by
    ``meta.sogo_reference``. Uses JSON element comparison, which behaves the
    same on SQLite (tests) and Postgres."""
    return find_sogo_tx(
        db,
        idempotency_key=idempotency_key,
        sogo_reference=sogo_reference,
        types=(TransactionType.gift_card,),
    )


def find_sogo_tx(
    db: Session,
    *,
    idempotency_key: str | None,
    sogo_reference: str | None,
    types: tuple[TransactionType, ...] = SOGO_TX_TYPES,
) -> Transaction | None:
    """Like ``find_gift_card_tx`` across the given Sogo transaction types."""
    for field, value in (
        ("sogo_idempotency_key", idempotency_key),
        ("sogo_reference", sogo_reference),
    ):
        if not value:
            continue
        found = (
            db.execute(
                select(Transaction).where(
                    Transaction.type.in_(types),
                    Transaction.meta[field].as_string() == str(value),
                )
            )
            .scalars()
            .first()
        )
        if found is not None:
            return found
    return None


class GiftCardFinaliser:
    """Applies Sogo outcomes to a gift card tx (spec 5.6, 5.7).

    Every method assumes the caller holds the tx row lock
    (``with_for_update`` + ``populate_existing``) and reassigns ``tx.meta``
    rather than mutating it. ``transition`` commits, which releases the lock."""

    def __init__(self, db: Session, tx_service, wallet, bill_service) -> None:
        self._db = db
        self._tx = tx_service
        self._wallet = wallet
        self._bill = bill_service

    def _flag_ops_review(self, tx: Transaction, status: str, source: str) -> str:
        tx.meta = {**(tx.meta or {}), "needs_ops_review": True, "sogo_status": status}
        self._db.commit()
        log.error(
            "gift card ops review: sogo status %s on tx %s (tx=%s) source=%s",
            status,
            tx.reference,
            tx.status.value,
            source,
        )
        return "ops_review"

    def _has_refund(self, tx: Transaction) -> bool:
        """Same lookup as ``TransactionService.create_refund``."""
        rows = self._db.execute(
            select(Transaction.meta)
            .where(Transaction.user_id == tx.user_id)
            .where(Transaction.type == TransactionType.refund)
        ).scalars()
        return any((m or {}).get("original_reference") == tx.reference for m in rows)

    def _stage_refund(self, tx: Transaction, reason: str) -> bool:
        """Refund row + wallet credit + ``meta.refund_reference`` /
        ``meta.refunded_amount`` on the original, all flushed and NOT committed.
        The caller commits once (with the failed transition) while holding the
        tx lock, so a duplicate delivery can never see failed without a refund.
        Idempotent like ``create_refund``.

        An Anchor wallet gets a ``processing`` refund and a staged outbox row in
        that same commit instead of a mirror credit (``refund_router``); returns
        True then, so the caller skips the failure-time push (settle sends it)."""
        out = credit_refund_ex(
            self._db,
            original_tx=tx,
            amount=tx.amount,
            reason=reason,
            tx_svc=self._tx,
            wallet_svc=self._wallet,
            commit=False,
        )
        refund = out.refund
        tx.meta = {
            **(tx.meta or {}),
            "refund_reference": refund.reference,
            "refunded_amount": str(Decimal(refund.amount).quantize(_CENT)),
        }
        return out.deferred

    def apply_sogo_status(
        self,
        tx: Transaction,
        status: str,
        *,
        sogo_reference: str | None,
        source: str,
        reason: str | None = None,
    ) -> str:
        status = normalise_sogo_status(status)
        meta = tx.meta or {}
        final = tx.status in _FINAL_TX_STATES

        if status == "processing":
            if final:
                return "already_processed"
            update: dict = {"sogo_status": "processing", "sogo_acknowledged": True}
            if sogo_reference and not meta.get("sogo_reference"):
                update["sogo_reference"] = sogo_reference
            tx.meta = {**meta, **update}
            self._db.commit()
            return "held"

        if status == "completed":
            if tx.status is TransactionStatus.success:
                return "already_processed"
            if final:
                # Refunded locally but Sogo delivered: never move money on a guess.
                return self._flag_ops_review(tx, status, source)
            if self._has_refund(tx):
                # Refunded by another path (e.g. a manual admin refund) while
                # Sogo still delivered: never deliver on top of a refund.
                return self._flag_ops_review(tx, status, source)
            update = {
                "sogo_status": "completed",
                "sogo_acknowledged": True,
                **self._completed_update(tx),
            }
            if sogo_reference and not meta.get("sogo_reference"):
                update["sogo_reference"] = sogo_reference
            tx.meta = {**meta, **update}
            self._tx.transition(
                tx,
                to_status=TransactionStatus.success,
                reason=f"sogo_completed:{source}",
            )
            self._after_completed(tx)
            return "completed"

        if status in GIFT_CARD_FAILURE_STATUSES:
            if tx.status is TransactionStatus.success:
                return self._flag_ops_review(tx, status, source)
            if tx.status is TransactionStatus.failed and not self._has_refund(tx):
                # A crash between the failed commit and the refund leaves no
                # refund row; _refund_and_credit is idempotent, so heal it.
                from app.services.bill_service import (
                    _CUSTOMER_FAILURE_REASON,
                    _safe_notify_failure_refund,
                )

                reason = reason or f"sogo_{status}:{source}"
                deferred = self._stage_refund(tx, reason)
                self._db.commit()
                if not deferred:
                    _safe_notify_failure_refund(
                        db=self._db, tx=tx, amount=tx.amount, reason=_CUSTOMER_FAILURE_REASON
                    )
                return "refund_healed"
            if final:
                return "already_processed"
            from app.services.bill_service import (
                _CUSTOMER_FAILURE_REASON,
                _safe_notify_failure_refund,
            )

            tx.meta = {**meta, "sogo_status": status}
            reason = reason or f"sogo_{status}:{source}"
            # Money first, state last: the transition's commit carries the
            # refund row, credit and marker in one transaction.
            deferred = self._stage_refund(tx, reason)
            self._tx.transition(tx, to_status=TransactionStatus.failed, reason=reason)
            if not deferred:
                _safe_notify_failure_refund(
                    db=self._db, tx=tx, amount=tx.amount, reason=_CUSTOMER_FAILURE_REASON
                )
            return "refunded"

        # Unknown status: never guess a refund. Hold for ops.
        return self._flag_ops_review(tx, status or "unknown", source)

    def _completed_update(self, tx: Transaction) -> dict:
        """Extra ``meta`` written with the success transition. Gift cards then
        wait for their codes; other Sogo products override this."""
        return {"codes_status": "pending"}

    def _after_completed(self, tx: Transaction) -> None:
        """After the success commit. Gift cards fetch their codes."""
        self._enqueue_fetch(tx.reference)

    @staticmethod
    def _enqueue_fetch(reference: str) -> None:
        """After the success commit. A broker fault must never undo the
        success: the sweep (and the next webhook) retry the fetch."""
        try:
            from app.workers.tasks.gift_card_tasks import fetch_gift_card_codes

            fetch_gift_card_codes.delay(reference)
        except Exception as exc:  # noqa: BLE001
            log.error(
                "gift card: code fetch enqueue failed tx=%s err=%s",
                reference,
                type(exc).__name__,
            )

    def store_codes(self, tx: Transaction, raw_codes: list) -> bool:
        return GiftCardCodeStore(self._db).store_codes(tx, raw_codes)


class GiftCardCodeStore:
    """Writes fetched codes onto a gift card tx. Needs no wallet or refund
    machinery, so the code-fetch task uses it directly."""

    def __init__(self, db: Session) -> None:
        self._db = db

    def store_codes(self, tx: Transaction, raw_codes: list) -> bool:
        """First write wins. Returns False (leaving ``pending``) when nothing
        parsable arrived. Commits, releasing the caller's row lock."""
        meta = tx.meta or {}
        if meta.get("delivered_items"):
            return True
        items = parse_gift_card_codes(raw_codes)
        if not items:
            log.warning("gift card: no parsable codes for tx %s", tx.reference)
            return False
        notify = not meta.get("codes_notified")
        tx.meta = {
            **meta,
            "delivered_items": seal_items(items),
            "codes_status": "delivered",
            "codes_notified": True,
        }
        self._db.commit()
        if notify:
            self._notify_delivered(tx)
        return True

    def _notify_delivered(self, tx: Transaction) -> None:
        """Push only, never the code. Faults are logged and swallowed."""
        try:
            from app.services.notification_service import NotificationEvent
            from app.workers.tasks.notification_tasks import dispatch_delay

            meta = tx.meta or {}
            dispatch_delay(
                user_id=str(tx.user_id),
                user_email="",
                event=NotificationEvent.gift_card_delivered,
                context={
                    "brand": str(meta.get("brand") or ""),
                    "reference": tx.reference,
                },
            )
        except Exception as exc:  # noqa: BLE001
            log.error(
                "notify: gift card delivered dispatch failed tx=%s err=%s",
                tx.reference,
                type(exc).__name__,
            )
