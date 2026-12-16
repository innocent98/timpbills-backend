"""Recharge cards (ePIN) through Sogo: stock, price, limits, sealed pack store.

An ePIN order is 1 to 5 packs; a pack is 10 airtime cards of one network and
denomination, delivered by Sogo as ONE image. Sold at face value (fee 0).
The image is the recharge value: it is stored only through ``store_pack``
(sealed, in ``epin_packs``), never in ``Transaction.meta``, a log line, a push,
an email, the idempotency cache or an admin view.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.core.sealed_bytes import open_bytes, seal_bytes
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.epin_pack import EpinPack
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.integrations.sogo.errors import SogoPermanentError, SogoTemporaryError
from app.integrations.sogo.schemas import SogoEpinStock

PACK_SIZE = 10
DENOMINATIONS = (100, 200, 500, 1000)
MAX_PACKS = 5
# Our slug -> (Sogo network code, display name, two-letter mark).
NETWORKS: dict[str, tuple[str, str, str]] = {
    "mtn": ("mtn", "MTN", "MT"),
    "glo": ("glo", "Glo", "GL"),
    "airtel": ("airtel", "Airtel", "AI"),
    "9mobile": ("t2mobile", "9mobile", "9M"),
}
_VELOCITY_STATUSES = (
    TransactionStatus.pending,
    TransactionStatus.processing,
    TransactionStatus.success,
)
_STOCK_KEY = "epin:stock"


class InvalidEpinRequest(Exception):
    """Unknown network, a denomination we do not sell, or quantity out of range."""


class EpinOutOfStock(Exception):
    """Sogo has fewer packs than asked for. Raised before any debit."""


class EpinProviderUnavailable(Exception):
    """Sogo could not answer: not the user's fault, nothing was debited."""


class EpinPurchaseInProgress(Exception):
    """Another recharge card order by this user holds the purchase lock."""


class EpinLockUnavailable(Exception):
    """Redis failed while taking the purchase lock; fail closed."""


class EpinLimitExceeded(Exception):
    """``reason``: per_tx | daily_amount | daily_count | account_age."""

    def __init__(self, reason: str, *, limit: Decimal | None = None) -> None:
        self.reason = reason
        self.limit = limit
        super().__init__(reason)


@dataclass(frozen=True)
class EpinOrder:
    network: str  # our slug
    sogo_network: str
    network_name: str
    denomination: int
    quantity: int
    total: Decimal

    @property
    def title(self) -> str:
        return f"{self.network_name} airtime PIN x{self.quantity}"


def price(denomination: int, quantity: int) -> Decimal:
    """Face value: ``denomination x 10 cards x packs``. No fee."""
    return Decimal(denomination * PACK_SIZE * quantity)


def build_order(network: str, denomination: int, quantity: int) -> EpinOrder:
    entry = NETWORKS.get((network or "").strip().lower())
    if entry is None:
        raise InvalidEpinRequest("Choose a network.")
    if denomination not in DENOMINATIONS:
        raise InvalidEpinRequest("Choose a card value.")
    if not 1 <= quantity <= MAX_PACKS:
        raise InvalidEpinRequest(f"You can buy 1 to {MAX_PACKS} packs at a time.")
    slug = network.strip().lower()
    return EpinOrder(
        network=slug,
        sogo_network=entry[0],
        network_name=entry[1],
        denomination=denomination,
        quantity=quantity,
        total=price(denomination, quantity),
    )


class EpinService:
    def __init__(self, db: Session, redis: Redis, sogo) -> None:
        self._db = db
        self._redis = redis
        self._sogo = sogo

    # ── stock ────────────────────────────────────────────────────────────
    async def stock(self, *, fresh: bool = False) -> SogoEpinStock:
        """Cached for ``EPIN_STOCK_TTL_SECONDS`` (browsing); ``fresh=True`` skips
        the cache (the purchase check)."""
        if not fresh:
            try:
                raw = await self._redis.get(_STOCK_KEY)
            except RedisError as exc:
                log.warning("epin stock cache read failed: %s", type(exc).__name__)
                raw = None
            if raw:
                try:
                    data = json.loads(raw)
                    return SogoEpinStock(
                        stock={
                            n: {int(d): int(c) for d, c in v.items()}
                            for n, v in data["stock"].items()
                        },
                        pack_size=int(data["pack_size"]),
                        max_packs=int(data["max_packs"]),
                    )
                except (ValueError, KeyError, TypeError, AttributeError):
                    log.warning("epin stock cache unreadable; refetching")
        try:
            stock = await self._sogo.epin_stock()
        except (SogoTemporaryError, SogoPermanentError) as exc:
            log.warning("epin stock unavailable: code=%s status=%s", exc.code, exc.http_status)
            raise EpinProviderUnavailable() from None
        try:
            await self._redis.set(
                _STOCK_KEY,
                json.dumps(
                    {
                        "stock": {
                            n: {str(d): c for d, c in v.items()} for n, v in stock.stock.items()
                        },
                        "pack_size": stock.pack_size,
                        "max_packs": stock.max_packs,
                    }
                ),
                ex=settings.EPIN_STOCK_TTL_SECONDS,
            )
        except RedisError as exc:
            log.warning("epin stock cache write failed: %s", type(exc).__name__)
        return stock

    async def require_in_stock(self, order: EpinOrder) -> None:
        stock = await self.stock(fresh=True)
        if stock.available(order.sogo_network, order.denomination) < order.quantity:
            raise EpinOutOfStock()

    # ── catalogue ────────────────────────────────────────────────────────
    async def airtime_tab(self) -> dict:
        """The airtime half of the app's one-screen contract."""
        stock = await self.stock()
        networks = []
        for slug, (code, name, init) in NETWORKS.items():
            values = [d for d in DENOMINATIONS if stock.available(code, d) > 0]
            networks.append({"slug": slug, "name": name, "init": init, "values": values})
        return {
            "id": "airtime",
            "label": "Airtime PIN",
            "delivery": "image",
            "networks": networks,
            "values": list(DENOMINATIONS),
            "min_qty": 1,
            "max_qty": MAX_PACKS,
            "unit": "pack",
            "cards_per_pack": PACK_SIZE,
        }

    # ── limits (N9) ──────────────────────────────────────────────────────
    def check_limits(self, user: User, total: Decimal) -> None:
        """Run inside the per-user purchase lock. Failed and refunded orders
        free the headroom; pending, processing and successful ones count."""
        if total > settings.EPIN_MAX_PER_TX_NGN:
            raise EpinLimitExceeded("per_tx", limit=settings.EPIN_MAX_PER_TX_NGN)
        created = user.created_at
        if created is not None:
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            if datetime.now(UTC) - created < timedelta(hours=settings.EPIN_MIN_ACCOUNT_AGE_HOURS):
                raise EpinLimitExceeded("account_age")
        since = datetime.now(UTC) - timedelta(hours=24)
        spent, count = self._db.execute(
            select(func.coalesce(func.sum(Transaction.amount), 0), func.count(Transaction.id))
            .where(Transaction.user_id == user.id)
            .where(Transaction.type == TransactionType.epin)
            .where(Transaction.status.in_(_VELOCITY_STATUSES))
            .where(Transaction.created_at >= since)
        ).one()
        if count >= settings.EPIN_DAILY_MAX_COUNT:
            raise EpinLimitExceeded("daily_count")
        if Decimal(spent) + total > settings.EPIN_DAILY_LIMIT_NGN:
            raise EpinLimitExceeded("daily_amount", limit=settings.EPIN_DAILY_LIMIT_NGN)


class EpinPackStore:
    """Sealed pack images. Needs no wallet or refund machinery."""

    def __init__(self, db: Session) -> None:
        self._db = db

    def count(self, tx: Transaction) -> int:
        return int(
            self._db.execute(
                select(func.count(EpinPack.id)).where(EpinPack.transaction_id == tx.id)
            ).scalar_one()
        )

    def store_pack(
        self, tx: Transaction, card: dict, position: int, content_type: str, image: bytes
    ) -> bool:
        """First write wins per pack. A pack is identified by Sogo's pack id
        (``pos<N>`` from list position only when Sogo sends none), never by list
        position alone, so a reordered or partial list cannot store one pack twice
        and miss another. ``idx`` is assigned here, in arrival order. Flushes,
        never commits: the caller commits packs and the status change together.
        A concurrent writer losing the race returns False."""
        raw_id = card.get("id")
        pack_id = (str(raw_id) if raw_id is not None else f"pos{position}")[:64]
        exists = self._db.execute(
            select(EpinPack.id).where(
                EpinPack.transaction_id == tx.id, EpinPack.sogo_pack_id == pack_id
            )
        ).first()
        if exists is not None:
            return False
        next_idx = self._db.execute(
            select(func.coalesce(func.max(EpinPack.idx), -1) + 1).where(
                EpinPack.transaction_id == tx.id
            )
        ).scalar_one()
        meta = tx.meta or {}
        try:
            with self._db.begin_nested():
                self._db.add(
                    EpinPack(
                        transaction_id=tx.id,
                        idx=int(next_idx),
                        sogo_pack_id=pack_id,
                        network=str(meta.get("network") or card.get("network") or "")[:16],
                        denomination=int(meta.get("denomination") or card.get("denomination") or 0),
                        content_type=content_type[:32],
                        ciphertext=seal_bytes(image, owner=tx.reference),
                    )
                )
        except IntegrityError:
            return False  # another writer stored it first
        return True

    def read_pack(self, tx: Transaction, idx: int) -> tuple[str, bytes] | None:
        """``(content_type, image bytes)`` or None when there is no such pack or
        it cannot be opened (logged without any bytes)."""
        row = self._db.execute(
            select(EpinPack).where(EpinPack.transaction_id == tx.id, EpinPack.idx == idx)
        ).scalar_one_or_none()
        if row is None:
            return None
        try:
            return row.content_type, open_bytes(row.ciphertext, owner=tx.reference)
        except ValueError:
            log.error("epin pack could not be opened tx=%s idx=%s", tx.reference, idx)
            return None
