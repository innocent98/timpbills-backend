"""Transaction facts for AML monitoring (plan Task 6a, section 4.2).

``write_fact`` is called by ``TransactionService`` for every row it creates,
inside the same database transaction: the fact and the transaction commit or
roll back together. Working out the counterparty is pure Python and guarded,
so odd ``meta`` gives a minimal row (direction only) and never fails a money
move; only a database error on the insert itself fails it, by design.

Counterparty keys:
- ``user:<uuid>`` for another Timpbills user (P2P);
- ``bank:<hmac>`` for a bank account: HMAC-SHA256 of the account digits under
  ``AML_COUNTERPARTY_HASH_KEY`` (or a key derived from ``SECRET_KEY`` when
  unset). Digits only, no bank code, because inbound credits give a bank NAME
  and outbound transfers a bank CODE; matching on the number lets "money in
  from X, money out to X" line up. A 10 digit NUBAN can repeat across banks;
  for monitoring signals that rare collision is acceptable.

The hash key must not change once facts exist: a new key gives every account a
new key and breaks the history the rules compare against (see the SOP).
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.core import request_context
from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import TransactionType
from app.db.models.transaction import Transaction
from app.db.models.transaction_fact import TransactionFact
from app.utils.masking import mask_account_number

NAME_MAX = 140
MASK_MAX = 24

OUT, IN, INTERNAL = "out", "in", "internal"
DIRECTIONS = (IN, OUT, INTERNAL)
_BANK_KEY_RE = re.compile(r"^bank:[0-9a-f]{32}$")

DIRECTION_BY_TYPE: dict[TransactionType, str] = {
    TransactionType.wallet_funding: IN,
    TransactionType.p2p_received: IN,
    TransactionType.refund: IN,
    TransactionType.reward: IN,
    TransactionType.airtime: OUT,
    TransactionType.data: OUT,
    TransactionType.electricity: OUT,
    TransactionType.cable: OUT,
    TransactionType.flight: OUT,
    TransactionType.education: OUT,
    TransactionType.international_airtime: OUT,
    TransactionType.gift_card: OUT,
    TransactionType.betting_funding: OUT,
    TransactionType.epin: OUT,
    TransactionType.reward_clawback: OUT,
    TransactionType.p2p_sent: OUT,
    TransactionType.bank_transfer: OUT,
    TransactionType.transfer_fee: OUT,
    TransactionType.levy: OUT,
    # Moving a balance from the Paystack wallet to Anchor: no money in or out.
    TransactionType.migration: INTERNAL,
    # Virtual cards: the fee and money added leave the wallet; money moved
    # back comes in. Card payments are not transactions.
    TransactionType.card_fee: OUT,
    TransactionType.card_funding: OUT,
    TransactionType.card_unfunding: IN,
    # Savings pockets: an earmark inside the same account; nothing leaves.
    TransactionType.pocket_deposit: INTERNAL,
    TransactionType.pocket_withdrawal: INTERNAL,
}


@dataclass(frozen=True)
class Counterparty:
    key: str | None = None
    name: str | None = None
    mask: str | None = None


def _text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:limit] or None


def _digits(value: Any) -> str:
    return "".join(ch for ch in value if ch.isdigit()) if isinstance(value, str) else ""


def _hash_key() -> bytes:
    configured = getattr(settings, "AML_COUNTERPARTY_HASH_KEY", None)
    if configured:
        return configured.encode()
    return hmac.new(
        settings.SECRET_KEY.encode(), b"aml-counterparty-key-v1", hashlib.sha256
    ).digest()


def bank_key(account_number: str | None) -> str | None:
    """``bank:<32 hex>`` for an account number; None when it is not one."""
    digits = _digits(account_number)
    if not 6 <= len(digits) <= 20:
        return None
    mac = hmac.new(_hash_key(), digits.encode(), hashlib.sha256).hexdigest()
    return f"bank:{mac[:32]}"


def keyed_tag(value: str) -> str:
    """A short keyed hash for grouping a device id or IP address without
    storing it (AML rule R09)."""
    return hmac.new(_hash_key(), f"tag|{value}".encode(), hashlib.sha256).hexdigest()[:16]


def phone_key(phone: str | None) -> str | None:
    """``phone:<32 hex>`` keyed on the last 10 digits, so ``+234 801...`` and
    ``0801...`` give the same key (watch list, Task 10). None when too short."""
    digits = _digits(phone)
    if len(digits) < 10:
        return None
    mac = hmac.new(_hash_key(), b"phone|" + digits[-10:].encode(), hashlib.sha256).hexdigest()
    return f"phone:{mac[:32]}"


# What a purchase is for: who receives it and which product. A release of a
# held purchase must cover only that exact purchase (Task 6b review finding),
# so the gate fingerprints a keyed hash of these, never the raw values.
_BILL_TARGET_KEYS = (
    "meter_number",
    "smartcard_number",
    "account_id",
    "profile_id",
    "phone",
)
_BILL_PRODUCT_KEYS = (
    "service_id",
    "network",
    "variation_code",
    "plan_code",
    "meter_type",
    "mode",
    "product_id",
    "face_amount",
    "quantity",
    "denomination",
    "country_code",
    "operator_id",
    "bet_provider",
)


def bill_key(tx_type: TransactionType | str, meta: dict | None) -> str:
    """``bill:<32 hex>``: a keyed hash of the purchase's recipient and
    product, so "airtime 5,000 to phone A" never matches phone B."""
    meta = meta or {}
    kind = tx_type.value if isinstance(tx_type, TransactionType) else str(tx_type)
    parts = [kind] + [
        f"{k}={str(meta[k]).strip().lower()}"
        for k in (*_BILL_TARGET_KEYS, *_BILL_PRODUCT_KEYS)
        if meta.get(k) not in (None, "")
    ]
    mac = hmac.new(_hash_key(), "|".join(parts).encode(), hashlib.sha256).hexdigest()
    return f"bill:{mac[:32]}"


def user_counterparty(user_id: UUID | str, *, name: str | None = None) -> Counterparty:
    return Counterparty(key=f"user:{UUID(str(user_id))}", name=_text(name, NAME_MAX))


def business_counterparty(business_id: UUID | str, *, name: str | None = None) -> Counterparty:
    """A verified business paid by merchant QR (``business:<uuid>``, business
    plan 4.7). The name is the registered name; never the owner's."""
    return Counterparty(key=f"business:{UUID(str(business_id))}", name=_text(name, NAME_MAX))


def card_counterparty(card_id: UUID | str) -> Counterparty:
    """The user's own virtual card (``card:<uuid>``): money added to it leaves
    the wallet (direction out), money moved back comes in (virtual cards plan
    4.5). The name is fixed text; never a card number."""
    return Counterparty(key=f"card:{UUID(str(card_id))}", name="Virtual card")


def bank_counterparty(account_number: str | None, *, name: str | None = None) -> Counterparty:
    digits = _digits(account_number)
    return Counterparty(
        key=bank_key(digits),
        name=_text(name, NAME_MAX),
        mask=mask_account_number(digits)[:MASK_MAX] if len(digits) >= 4 else None,
    )


def derive_counterparty(tx_type: TransactionType, meta: dict | None) -> Counterparty | None:
    """What ``meta`` alone says about the other side (used live and by the
    backfill). P2P rows carry no user id in ``meta``: callers pass it."""
    meta = meta if isinstance(meta, dict) else {}
    if tx_type is TransactionType.bank_transfer:
        return bank_counterparty(meta.get("account_number"), name=meta.get("account_name"))
    if tx_type is TransactionType.p2p_sent:
        return Counterparty(name=_text(meta.get("recipient_name"), NAME_MAX))
    if tx_type in (TransactionType.p2p_received, TransactionType.wallet_funding):
        mask = _text(meta.get("sender_account_masked"), MASK_MAX)
        name = _text(meta.get("sender_name"), NAME_MAX)
        if mask or name:
            return Counterparty(name=name, mask=mask)
    return None


def _customer_started(tx: Transaction, direction: str) -> bool:
    """Rows the customer started from the app: money out, and a card top up
    (wallet funding with no ``funding_channel``; bank credits carry one). A
    refund or a credit applied during the owner's own request (a status poll)
    must not look as if their phone started it."""
    if direction == OUT:
        return True
    meta = tx.meta if isinstance(tx.meta, dict) else {}
    return tx.type is TransactionType.wallet_funding and not meta.get("funding_channel")


def build_fact(
    tx: Transaction,
    *,
    counterparty: Counterparty | None = None,
    source: str = "live",
) -> TransactionFact:
    direction = DIRECTION_BY_TYPE.get(tx.type, OUT)
    try:
        cp = counterparty or derive_counterparty(tx.type, tx.meta) or Counterparty()
    except Exception as exc:  # noqa: BLE001 - facts never block a money move
        log.warning(
            "transaction facts: counterparty not derived tx=%s err=%s",
            tx.reference,
            type(exc).__name__,
        )
        cp = Counterparty()
    ctx = (
        request_context.for_owner(tx.user_id)
        if source == "live" and _customer_started(tx, direction)
        else None
    )
    return TransactionFact(
        transaction_id=tx.id,
        user_id=tx.user_id,
        created_at=tx.created_at or datetime.now(UTC),
        direction=direction,
        counterparty_key=cp.key,
        counterparty_name=cp.name,
        counterparty_mask=cp.mask,
        device_id=ctx.device_id if ctx else None,
        ip_address=ctx.ip_address if ctx else None,
        # Re-checked here too: request metadata must never fail a money row.
        app_build=request_context.clean_build(ctx.app_build) if ctx else None,
        app_platform=ctx.app_platform if ctx else None,
        source=source,
    )


def write_fact(
    db: Session, tx: Transaction, *, counterparty: Counterparty | None = None
) -> TransactionFact:
    """Stage the fact for a just-flushed ``tx`` (the caller flushes or commits)."""
    fact = build_fact(tx, counterparty=counterparty)
    db.add(fact)
    return fact


# ── the daily check (a creation path that skipped the service) ─────────────

MISSING_WINDOW = timedelta(hours=48)
MISSING_GRACE = timedelta(minutes=10)


def count_missing(db: Session, *, now: datetime | None = None) -> int:
    """Transactions created in the last 48 hours (older than 10 minutes, so a
    row still mid-commit is not counted) that have no facts row."""
    now = now or datetime.now(UTC)
    return (
        db.query(Transaction.id)
        .outerjoin(TransactionFact, TransactionFact.transaction_id == Transaction.id)
        .filter(TransactionFact.transaction_id.is_(None))
        .filter(Transaction.created_at >= now - MISSING_WINDOW)
        .filter(Transaction.created_at < now - MISSING_GRACE)
        .count()
    )


# ── admin search ─────────────────────────────────────────────────────────────


def counterparty_query_key(raw: str | None) -> str | None:
    """A typed counterparty (user id, ``user:<id>``, ``business:<id>`` or an account number) as
    the stored key. Anything else is None (the caller answers 400)."""
    value = (raw or "").strip()
    if not value:
        return None
    if _BANK_KEY_RE.fullmatch(value):
        return value
    if value.lower().startswith("business:"):
        try:
            return f"business:{UUID(value[9:])}"
        except ValueError:
            return None
    if value.lower().startswith("user:"):
        value = value[5:]
    try:
        return f"user:{UUID(value)}"
    except ValueError:
        pass
    if value.replace(" ", "").isdigit():
        return bank_key(value)
    return None
