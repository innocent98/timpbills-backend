"""Money requests (L17 to L19): one Anchor-active user asks another to pay.

Paying goes through ``AnchorMoneyService.send_p2p`` (the one money path); this
service owns create, list, decline, cancel, the anti-spam counts and lazy
expiry. Expiry is lazy: a pending row past ``expires_at`` is flipped to
``expired`` by whatever touches it and is excluded from every open count by
the query. The narration is never logged.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import MoneyRequestStatus, TransactionStatus
from app.db.models.money_request import MoneyRequest
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.services.anchor_money_errors import (
    AmountTooLow,
    LimitExceeded,
    PaymentsUnavailable,
    PurchaseInFlight,
    RequestNotOpen,
)
from app.services.outbound_limit_service import MIN_TRANSFER
from app.services.p2p_errors import RecipientNotFound
from app.services.p2p_recipient_service import P2PRecipientService, display_name

MAX_REQUEST_AMOUNT = Decimal("5000000.00")  # N12: tier 3 per transfer
EXPIRY_DAYS = 7
MAX_OPEN = 10
MAX_OPEN_PER_PAYEE = 3
MAX_NEW_PER_DAY = 20
LIST_LIMIT = 50
_LAGOS = ZoneInfo("Africa/Lagos")

REQUEST_LIMIT_MESSAGE = "You have too many open requests. Wait for some to be paid or cancel them."
REQUEST_LIMIT_PAYEE_MESSAGE = "You already have open requests with this person."
REQUEST_LIMIT_DAILY_MESSAGE = "You have reached today's request limit."
CANNOT_REQUEST_SELF_MESSAGE = "You cannot request money from yourself."
REQUEST_NOT_FOUND_MESSAGE = "We could not find that request."


@dataclass(frozen=True)
class PayableRequest:
    id: UUID
    requester_id: UUID
    amount: Decimal
    narration: str | None


class CannotRequestSelf(Exception):
    pass


class RequestLimit(Exception):
    """``kind``: open, payee or daily."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


class RequestNotFound(Exception):
    """Unknown, or the caller is not the right party for the action."""


def request_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, RequestLimit):
        message = {
            "open": REQUEST_LIMIT_MESSAGE,
            "payee": REQUEST_LIMIT_PAYEE_MESSAGE,
            "daily": REQUEST_LIMIT_DAILY_MESSAGE,
        }[exc.kind]
        return HTTPException(status_code=429, detail={"code": "REQUEST_LIMIT", "message": message})
    if isinstance(exc, CannotRequestSelf):
        return HTTPException(
            status_code=422,
            detail={"code": "CANNOT_REQUEST_SELF", "message": CANNOT_REQUEST_SELF_MESSAGE},
        )
    if isinstance(exc, RequestNotFound):
        return HTTPException(
            status_code=404,
            detail={"code": "REQUEST_NOT_FOUND", "message": REQUEST_NOT_FOUND_MESSAGE},
        )
    raise exc


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


class MoneyRequestService:
    def __init__(self, db: Session, redis, *, now=None) -> None:
        self._db = db
        self._redis = redis
        self._now = now or (lambda: datetime.now(UTC))

    # helpers ------------------------------------------------------------

    def _open_filter(self, now: datetime):
        return (
            MoneyRequest.status == MoneyRequestStatus.pending,
            MoneyRequest.expires_at > now,
        )

    def _expire_if_due(self, req: MoneyRequest) -> bool:
        """Flip a pending row past ``expires_at`` to expired. True if flipped.
        A payment in flight keeps it alive (the sweep or pay decides)."""
        if req.status != MoneyRequestStatus.pending:
            return False
        now = self._now()
        if _aware(req.expires_at) > now:
            return False
        if req.pay_transaction_id is not None:
            prior = self._db.get(Transaction, req.pay_transaction_id)
            if prior is not None and prior.status == TransactionStatus.pending:
                return False
        req.status = MoneyRequestStatus.expired
        req.resolved_at = now
        return True

    def _lock(self, request_id: str) -> MoneyRequest | None:
        try:
            rid = UUID(request_id)
        except (TypeError, ValueError):
            return None
        return self._db.execute(
            select(MoneyRequest)
            .where(MoneyRequest.id == rid)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()

    def _day_key(self, user_id: UUID) -> str:
        return f"p2p:request:day:{user_id}:{self._now().astimezone(_LAGOS):%Y%m%d}"

    async def _bump_daily(self, user_id: UUID) -> int:
        key = self._day_key(user_id)
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                pipe.expire(key, 2 * 86400, nx=True)
                n, _ = await pipe.execute()
        except RedisError as exc:
            log.error("p2p request counter unavailable err=%s", type(exc).__name__)
            raise PaymentsUnavailable("request counter unavailable") from None
        return int(n)

    def view(self, req: MoneyRequest, viewer_id: UUID) -> dict:
        incoming = req.payee_id == viewer_id
        other = self._db.get(User, req.requester_id if incoming else req.payee_id)
        return {
            "id": str(req.id),
            "status": req.status.value,
            "amount": Decimal(req.amount).quantize(Decimal("0.01")),
            "narration": req.narration,
            "other_party_name": display_name(other) if other is not None else "Timpbills user",
            "direction": "incoming" if incoming else "outgoing",
            "expires_at": req.expires_at,
            "created_at": req.created_at,
        }

    # create -------------------------------------------------------------

    async def create(
        self,
        requester: User,
        recipients: P2PRecipientService,
        recipient_ref: str,
        amount: Decimal,
        narration: str | None,
    ) -> MoneyRequest:
        """Raises AccountNotReady, RecipientExpired, CannotRequestSelf,
        AmountTooLow, LimitExceeded, RecipientNotFound, RequestLimit,
        PaymentsUnavailable. ``narration`` is already cleaned."""
        recipients.ensure_ready(requester)
        payee_id = recipients.read_ref(recipient_ref, requester.id)
        if payee_id == requester.id:
            raise CannotRequestSelf()
        if amount < MIN_TRANSFER:
            raise AmountTooLow()
        if amount > MAX_REQUEST_AMOUNT:
            raise LimitExceeded("per_transaction", limit=MAX_REQUEST_AMOUNT)
        payee = recipients.resolve_by_id(payee_id, requester.id)  # neutral 404

        # The Redis counter is awaited BEFORE any row lock: a DB lock held
        # across an await can freeze the event loop. A request refused after
        # the bump still uses a daily slot (fail closed).
        requester_id = requester.id
        today = await self._bump_daily(requester_id)
        if today > MAX_NEW_PER_DAY:
            self._db.rollback()
            raise RequestLimit("daily")

        # Serialise the requester's creates so the open counts cannot race.
        # No await from here to the commit.
        self._db.execute(select(User.id).where(User.id == requester_id).with_for_update())
        now = self._now()
        open_q = self._db.query(func.count(MoneyRequest.id)).filter(
            MoneyRequest.requester_id == requester_id, *self._open_filter(now)
        )
        if open_q.scalar() >= MAX_OPEN:
            self._db.rollback()
            raise RequestLimit("open")
        if open_q.filter(MoneyRequest.payee_id == payee.id).scalar() >= MAX_OPEN_PER_PAYEE:
            self._db.rollback()
            raise RequestLimit("payee")

        req = MoneyRequest(
            requester_id=requester_id,
            payee_id=payee.id,
            amount=amount,
            narration=narration,
            status=MoneyRequestStatus.pending,
            expires_at=now + timedelta(days=EXPIRY_DAYS),
        )
        self._db.add(req)
        self._db.commit()
        self._db.refresh(req)
        log.info("money_request created id=%s", req.id)
        return req

    # list ---------------------------------------------------------------

    def list(self, user: User, direction: str, status: str | None) -> list[dict]:
        col = MoneyRequest.payee_id if direction == "incoming" else MoneyRequest.requester_id
        now = self._now()
        stale = (
            self._db.query(MoneyRequest)
            .filter(
                col == user.id,
                MoneyRequest.status == MoneyRequestStatus.pending,
                MoneyRequest.expires_at <= now,
            )
            .all()
        )
        flipped = False
        for req in stale:
            flipped |= self._expire_if_due(req)
        if flipped:
            self._db.commit()
        q = self._db.query(MoneyRequest).filter(col == user.id)
        wanted = status or ("pending" if direction == "incoming" else None)
        if wanted:
            q = q.filter(MoneyRequest.status == MoneyRequestStatus(wanted))
        rows = q.order_by(MoneyRequest.created_at.desc(), MoneyRequest.id).limit(LIST_LIMIT).all()
        return [self.view(r, user.id) for r in rows]

    # pay (the lock and checks; the caller then runs send_p2p) ------------

    def lock_for_payment(self, payee: User, request_id: str) -> "PayableRequest":
        """SELECT FOR UPDATE, party and state checks, lazy expiry, then COMMIT
        so no row lock is held across the caller's awaits. ``send_p2p``
        re-validates the request under its own lock. Raises RequestNotFound,
        RequestNotOpen, PurchaseInFlight; the transaction is closed either
        way."""
        payee_id = payee.id
        req = self._lock(request_id)
        if req is None or req.payee_id != payee_id:
            self._db.rollback()
            raise RequestNotFound()
        if self._expire_if_due(req):
            self._db.commit()
            raise RequestNotOpen()
        if req.status != MoneyRequestStatus.pending:
            self._db.rollback()
            raise RequestNotOpen()
        if req.pay_transaction_id is not None:
            prior = self._db.get(Transaction, req.pay_transaction_id)
            if prior is not None and prior.status == TransactionStatus.pending:
                self._db.rollback()
                raise PurchaseInFlight()
            if prior is not None and prior.status == TransactionStatus.success:
                self._db.rollback()
                raise RequestNotOpen()
            req.pay_transaction_id = None  # the earlier attempt failed
        if _aware(req.expires_at) <= self._now():
            self._db.rollback()
            raise RequestNotOpen()
        out = PayableRequest(
            id=req.id,
            requester_id=req.requester_id,
            amount=Decimal(req.amount),
            narration=req.narration,
        )
        self._db.commit()  # release the row lock before any await
        return out

    # decline / cancel ------------------------------------------------------

    def _resolve(self, user: User, request_id: str, *, as_payee: bool, to: MoneyRequestStatus):
        req = self._lock(request_id)
        party = None if req is None else (req.payee_id if as_payee else req.requester_id)
        if req is None or party != user.id:
            self._db.rollback()
            raise RequestNotFound()
        if self._expire_if_due(req):
            self._db.commit()
            raise RequestNotOpen()
        if req.status != MoneyRequestStatus.pending:
            self._db.rollback()
            raise RequestNotOpen()
        if req.pay_transaction_id is not None:
            prior = self._db.get(Transaction, req.pay_transaction_id)
            if prior is not None and prior.status == TransactionStatus.pending:
                self._db.rollback()
                raise PurchaseInFlight()  # money may be moving: not now
        req.status = to
        req.resolved_at = self._now()
        self._db.commit()
        self._db.refresh(req)
        return req

    def decline(self, payee: User, request_id: str) -> MoneyRequest:
        return self._resolve(payee, request_id, as_payee=True, to=MoneyRequestStatus.declined)

    def cancel(self, requester: User, request_id: str) -> MoneyRequest:
        return self._resolve(requester, request_id, as_payee=False, to=MoneyRequestStatus.cancelled)


__all__ = [
    "CannotRequestSelf",
    "MoneyRequestService",
    "RecipientNotFound",
    "RequestLimit",
    "RequestNotFound",
    "request_http_error",
]
