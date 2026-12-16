"""Where the fake card product keeps its state.

``MemoryCardState`` (the default) is plain dicts: dev and unit tests, one
process. ``RedisCardState`` keeps the same maps in Redis hashes so every
gunicorn worker and Celery process on staging (``ANCHOR_CARDS_FAKE``) sees
the same fake cards, and they survive a restart or redeploy. A card the
database knows but Redis does not (made before the shared state existed, or
expired) is rebuilt from its ``cards`` row on first read.

Nothing here holds a card number: a fake reveal token is kept only as its
SHA-256, mapped to the card id, for five minutes.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable, Iterator, MutableMapping
from decimal import Decimal
from typing import Any, Generic, Protocol, TypeVar, cast

from pydantic import BaseModel

from app.integrations.anchor.schemas import AnchorCard, CardPayment, CardTransferResult

log = logging.getLogger(__name__)

_PREFIX = "anchor:fakecards:"
# Refreshed on every write, for every hash at once, so the maps never expire
# apart (a live card with a lost balance would read 0). A card read after its
# state expired is rebuilt from the database row; its transfers and payments
# are gone (staging only).
_TTL_SECONDS = 90 * 24 * 3600
_HASHES = ("cards", "balances", "transfers", "transfers_by_id", "transfer_account", "payments")

V = TypeVar("V")
M = TypeVar("M", bound=BaseModel)
CardRebuild = Callable[[str], tuple[AnchorCard, int] | None]


def reveal_key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class CardState(Protocol):
    @property
    def cards(self) -> MutableMapping[str, AnchorCard]: ...
    @property
    def balances(self) -> MutableMapping[str, int]: ...
    @property
    def transfers(self) -> MutableMapping[str, CardTransferResult]: ...  # by reference
    @property
    def transfers_by_id(self) -> MutableMapping[str, CardTransferResult]: ...
    @property
    def transfer_account(self) -> MutableMapping[str, str]: ...  # transfer id -> account
    @property
    def payments(self) -> MutableMapping[str, CardPayment]: ...

    def add_balance(self, card_id: str, delta_kobo: int) -> None: ...
    def put_reveal(self, token: str, card_id: str, ttl_seconds: int) -> None: ...
    def get_reveal(self, token: str) -> str | None: ...


class MemoryCardState:
    def __init__(self) -> None:
        self.cards: dict[str, AnchorCard] = {}
        self.balances: dict[str, int] = {}
        self.transfers: dict[str, CardTransferResult] = {}
        self.transfers_by_id: dict[str, CardTransferResult] = {}
        self.transfer_account: dict[str, str] = {}
        self.payments: dict[str, CardPayment] = {}
        self._reveals: dict[str, tuple[str, float]] = {}

    def add_balance(self, card_id: str, delta_kobo: int) -> None:
        self.balances[card_id] = self.balances.get(card_id, 0) + delta_kobo

    def put_reveal(self, token: str, card_id: str, ttl_seconds: int) -> None:
        self._reveals[reveal_key(token)] = (card_id, time.monotonic() + ttl_seconds)

    def get_reveal(self, token: str) -> str | None:
        found = self._reveals.get(reveal_key(token))
        if found is None or found[1] < time.monotonic():
            return None
        return found[0]


class _RedisHash(MutableMapping[str, V], Generic[V]):
    """One Redis hash as a mapping. ``on_miss`` may produce a value for a key
    the hash lacks; it is stored (only if still absent) and returned."""

    def __init__(
        self,
        redis: Any,
        name: str,
        encode: Callable[[V], str],
        decode: Callable[[str], V],
        on_miss: Callable[[str], V | None] | None = None,
    ) -> None:
        self._r = redis
        self._key = _PREFIX + name
        self._encode = encode
        self._decode = decode
        self._on_miss = on_miss

    def __getitem__(self, key: str) -> V:
        raw = self._r.hget(self._key, key)
        if raw is None and self._on_miss is not None:
            made = self._on_miss(key)
            if made is not None:
                self._write(lambda pipe: pipe.hsetnx(self._key, key, self._encode(made)))
                raw = self._r.hget(self._key, key)
        if raw is None:
            raise KeyError(key)
        return self._decode(raw)

    def _write(self, op: Callable[[Any], Any]) -> None:
        pipe = self._r.pipeline()
        op(pipe)
        for name in _HASHES:
            pipe.expire(_PREFIX + name, _TTL_SECONDS)
        pipe.execute()

    def __setitem__(self, key: str, value: V) -> None:
        self._write(lambda pipe: pipe.hset(self._key, key, self._encode(value)))

    def __delitem__(self, key: str) -> None:
        if not self._r.hdel(self._key, key):
            raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(self._r.hkeys(self._key))

    def __len__(self) -> int:
        return int(self._r.hlen(self._key))

    def incr(self, key: str, delta: int) -> None:
        self._write(lambda pipe: pipe.hincrby(self._key, key, delta))

    def setdefault_raw(self, key: str, value: str) -> None:
        self._write(lambda pipe: pipe.hsetnx(self._key, key, value))


def _model(cls: type[M]) -> tuple[Callable[[M], str], Callable[[str], M]]:
    return (lambda m: m.model_dump_json()), cls.model_validate_json


class RedisCardState:
    """The maps of ``MemoryCardState`` in Redis (sync client, as the app's
    other sync fakes). ``rebuild`` turns an Anchor card id into the card and
    its balance in kobo from our database, or None."""

    def __init__(self, redis: Any, rebuild: CardRebuild | None = None) -> None:
        self._r = redis
        self._rebuild = rebuild
        self.balances: _RedisHash[int] = _RedisHash(redis, "balances", str, int)
        self.cards: _RedisHash[AnchorCard] = _RedisHash(
            redis, "cards", *_model(AnchorCard), on_miss=self._rebuild_card
        )
        self.transfers: _RedisHash[CardTransferResult] = _RedisHash(
            redis, "transfers", *_model(CardTransferResult)
        )
        self.transfers_by_id: _RedisHash[CardTransferResult] = _RedisHash(
            redis, "transfers_by_id", *_model(CardTransferResult)
        )
        self.transfer_account: _RedisHash[str] = _RedisHash(redis, "transfer_account", str, str)
        self.payments: _RedisHash[CardPayment] = _RedisHash(redis, "payments", *_model(CardPayment))

    @classmethod
    def from_url(cls, url: str, rebuild: CardRebuild | None = None) -> RedisCardState:
        from redis import Redis  # noqa: PLC0415

        return cls(Redis.from_url(url, decode_responses=True), rebuild)

    def _rebuild_card(self, card_id: str) -> AnchorCard | None:
        if self._rebuild is None:
            return None
        found = self._rebuild(card_id)
        if found is None:
            return None
        card, balance_kobo = found
        self.balances.setdefault_raw(card_id, str(balance_kobo))
        log.info("fake_card_rebuilt_from_db card=%s status=%s", card_id, card.status)
        return card

    def add_balance(self, card_id: str, delta_kobo: int) -> None:
        self.balances.incr(card_id, delta_kobo)

    def put_reveal(self, token: str, card_id: str, ttl_seconds: int) -> None:
        self._r.set(f"{_PREFIX}reveal:{reveal_key(token)}", card_id, ex=ttl_seconds)

    def get_reveal(self, token: str) -> str | None:
        raw = self._r.get(f"{_PREFIX}reveal:{reveal_key(token)}")
        return raw if isinstance(raw, str) else None


# Our card status -> the fake's Anchor status, for a rebuilt card.
_REBUILT_STATUS = {
    "creating": "PENDING",  # made at Anchor, not yet active on our side
    "frozen": "INACTIVE",
    "compliance_frozen": "INACTIVE",
    "terminating": "INACTIVE",
    "terminated": "CANCELLED",
}


def card_from_db(anchor_card_id: str) -> tuple[AnchorCard, int] | None:
    """The ``rebuild`` hook of the staging fake: its own short session."""
    from app.db.session import SessionLocal  # noqa: PLC0415

    with SessionLocal() as db:
        return card_from_row(db, anchor_card_id)


def card_from_row(db: Any, anchor_card_id: str) -> tuple[AnchorCard, int] | None:
    """The fake card for a ``cards`` row, so a card made before the shared
    state (or whose state expired) keeps working. ACTIVE unless the row says
    creating (PENDING), frozen or closing (INACTIVE) or closed (CANCELLED); the balance is the row's last cached balance. A failed
    card, or an id we do not know, gives None (the card stays missing)."""
    from app.db.models.card import Card  # noqa: PLC0415

    row = db.query(Card).filter(Card.anchor_card_id == anchor_card_id).one_or_none()
    if row is None or row.status == "failed":
        return None
    card = AnchorCard(
        id=anchor_card_id,
        status=_REBUILT_STATUS.get(str(row.status), "ACTIVE"),
        description=row.anchor_description,
        currency=str(row.currency or "NGN"),
        product_name=str(row.product_name),
        last4=cast(str | None, row.last4),
        masked_pan=cast(str | None, row.masked_pan),
        customer_id=str(row.anchor_customer_id),
        account_id=str(row.deposit_account_id),
    )
    return card, int(Decimal(str(row.balance_cached or 0)) * 100)
