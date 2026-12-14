"""The rule interface and the data every rule reads (AML plan 4.3).

A rule looks at what is NEW since the engine's cursor (``window.since``) and,
for each new event, at the rolling window that ENDS at that event. So a burst
is found even when the engine runs late, and a rerun over the same data finds
the same thing under the same dedupe key.

A rule never writes. It returns ``AlertCandidate``s; the engine raises them.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.transaction_fact import TransactionFact
from app.services.aml.alert_service import AlertCandidate
from app.services.outbound_limit_service import COUNTED_TYPES
from app.services.recall_reference import not_return
from app.services.transaction_facts_service import DIRECTION_BY_TYPE, IN, OUT

LAGOS = ZoneInfo("Africa/Lagos")

# A transaction in one of these states did not move money (or moved it back).
NOT_MONEY = (
    TransactionStatus.failed,
    TransactionStatus.refunded,
    TransactionStatus.refund_pending,
)
# Money SENT to someone or somewhere (the types that count toward the limits).
TRANSFER_TYPES = frozenset(COUNTED_TYPES)
# Money that arrived from outside the account. Refunds, rewards and money moved
# back from the user's own card are the user's own money and do not count.
CREDIT_TYPES = frozenset({TransactionType.wallet_funding, TransactionType.p2p_received})
# Money that left, including purchases. Fees and clawbacks are ours, not theirs.
SPEND_TYPES = frozenset(t for t, d in DIRECTION_BY_TYPE.items() if d == OUT) - frozenset(
    {
        TransactionType.transfer_fee,
        TransactionType.levy,
        TransactionType.reward_clawback,
        TransactionType.card_fee,
    }
)

_CHUNK = 500


class RuleParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


def aware(dt: datetime) -> datetime:
    """SQLite hands back naive datetimes; every stored time is UTC."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def naira(value: Decimal) -> str:
    return str(Decimal(value).quantize(Decimal("0.01")))


@dataclass(frozen=True)
class Event:
    """One transaction as a rule sees it. ``tx_id`` is None for a payment that
    has not happened yet (the gate's hold check)."""

    tx_id: UUID | None
    user_id: UUID
    at: datetime
    type: TransactionType | None
    amount: Decimal
    counterparty_key: str | None = None
    counterparty_name: str | None = None
    reference: str | None = None
    is_transfer: bool = False
    is_credit: bool = False
    is_spend: bool = False


def chunks(values: Iterable, size: int = _CHUNK) -> Iterator[list]:
    items = list(values)
    for i in range(0, len(items), size):
        yield items[i : i + size]


def load_events(
    db: Session, user_ids: Iterable[UUID], start: datetime, end: datetime
) -> dict[UUID, list[Event]]:
    """Money-moving events per user in [start, end], oldest first."""
    out: dict[UUID, list[Event]] = {}
    for ids in chunks(user_ids):
        rows = (
            db.query(
                Transaction.id,
                Transaction.user_id,
                Transaction.created_at,
                Transaction.type,
                Transaction.amount,
                Transaction.reference,
                TransactionFact.counterparty_key,
                TransactionFact.counterparty_name,
            )
            .outerjoin(TransactionFact, TransactionFact.transaction_id == Transaction.id)
            .filter(
                Transaction.user_id.in_(ids),
                Transaction.created_at >= start,
                Transaction.created_at <= end,
                Transaction.status.notin_(NOT_MONEY),
                # Both legs of a forced reversal (AML Task 9).
                not_return(Transaction.reference),
            )
            .order_by(Transaction.created_at, Transaction.id)
            .all()
        )
        for r in rows:
            out.setdefault(r.user_id, []).append(
                Event(
                    tx_id=r.id,
                    user_id=r.user_id,
                    at=aware(r.created_at),
                    type=r.type,
                    amount=Decimal(r.amount),
                    counterparty_key=r.counterparty_key,
                    counterparty_name=r.counterparty_name,
                    reference=r.reference,
                    is_transfer=r.type in TRANSFER_TYPES,
                    is_credit=r.type in CREDIT_TYPES,
                    is_spend=r.type in SPEND_TYPES,
                )
            )
    return out


def first_paid(db: Session, user_id: UUID, keys: Iterable[str]) -> dict[str, datetime]:
    """When this user first sent money to each of these counterparties."""
    out: dict[str, datetime] = {}
    for batch in chunks(set(keys)):
        rows = (
            db.query(TransactionFact.counterparty_key, TransactionFact.created_at)
            .join(Transaction, Transaction.id == TransactionFact.transaction_id)
            .filter(
                TransactionFact.user_id == user_id,
                TransactionFact.direction == OUT,
                TransactionFact.counterparty_key.in_(batch),
                Transaction.status.notin_(NOT_MONEY),
                not_return(Transaction.reference),
            )
            .order_by(TransactionFact.created_at)
            .all()
        )
        for key, at in rows:
            out.setdefault(key, aware(at))
    return out


@dataclass
class Window:
    """What one rule evaluation may look at."""

    db: Session
    since: datetime
    now: datetime
    # Users with a new transaction since the cursor.
    users: set[UUID]
    params: RuleParams
    severity: str
    rule_code: str
    previous_cursor: datetime | None = None
    _cache: dict = field(default_factory=dict)

    def events(self, lookback: timedelta) -> dict[UUID, list[Event]]:
        """Events of the candidate users from ``lookback`` before the cursor."""
        start = self.since - lookback
        cached = self._cache.get("events")
        if cached is None or cached[0] > start:
            cached = (start, load_events(self.db, self.users, start, self.now))
            self._cache["events"] = cached
        return cached[1]

    def is_new(self, event: Event) -> bool:
        return event.at >= self.since

    def candidate(
        self,
        *,
        user_id: UUID | None,
        subject: str,
        at: datetime,
        context: dict,
        severity: str | None = None,
        cooldown: timedelta | None = None,
    ) -> AlertCandidate:
        """``subject`` names what the finding is about (no personal data); the
        dedupe key is rule, subject and the Lagos date of the triggering event."""
        day = at.astimezone(LAGOS).strftime("%Y%m%d")
        return AlertCandidate(
            rule_code=self.rule_code,
            user_id=user_id,
            severity=severity or self.severity,
            dedupe_key=f"{self.rule_code}:{subject}:{day}",
            context=context,
            cooldown=cooldown,
        )


def within(events: list[Event], end: datetime, span: timedelta) -> list[Event]:
    """Events in (end - span, end]."""
    return [e for e in events if end - span < e.at <= end]


def doubling_step(count: int, least: int) -> int:
    """The largest ``least * 2^k`` that ``count`` reached (0 below ``least``).

    Used in a finding's subject when a count keeps growing: it is news again
    when it doubles, not every time it rises by one."""
    if count < least:
        return 0
    step = least
    while step * 2 <= count:
        step *= 2
    return step


def refs(events: Iterable[Event], limit: int = 20) -> list[str]:
    return [e.reference for e in events if e.reference][-limit:]


class Rule:
    code: str
    name: str
    description: str
    params_model: type[RuleParams]
    default_severity: str = "medium"
    default_action: str = "alert"
    can_hold: bool = False

    def defaults(self) -> dict:
        return self.params_model().model_dump(mode="json")

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        raise NotImplementedError

    def hold_finding(
        self,
        db: Session,
        params: RuleParams,
        *,
        user_id: UUID,
        rail: str,
        amount: Decimal,
        counterparty_key: str | None,
        now: datetime,
    ) -> dict | None:
        """Context when this not yet made payment must wait for review."""
        return None


__all__ = [
    "CREDIT_TYPES",
    "IN",
    "OUT",
    "SPEND_TYPES",
    "TRANSFER_TYPES",
    "Event",
    "Rule",
    "RuleParams",
    "Window",
    "aware",
    "first_paid",
    "load_events",
    "naira",
    "refs",
    "within",
]
