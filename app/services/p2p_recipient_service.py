"""Recipient lookup for user to user transfers (privacy first).

Reachable recipient: active, not deleted, not anonymised, wallet on Anchor,
AnchorAccount active, and not the caller. Everything else is one
``RecipientNotFound``. The recipient's balance, cap, tier and spend lock are
never consulted (N8). Logs carry outcome and sender id only.
"""

import base64
import hashlib
import time
from datetime import timedelta
from uuid import UUID, uuid4

from cryptography.fernet import Fernet, InvalidToken
from jwt import PyJWTError
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.core.security import create_access_token, decode_token
from app.db.models._enums import WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services.anchor_money_errors import PaymentsUnavailable
from app.services.anchor_rollout import anchor_enabled_for, balance_moving, public_switch_on
from app.services.p2p_errors import (
    AccountNotReady,
    LookupLimit,
    RecipientExpired,
    RecipientNotFound,
    SendingBalanceMoving,
    SendingFrozenUntilBvn,
)
from app.services.user_access_errors import NO_SIGN_IN_STATES

REF_SCOPE = "p2p-recipient"
REF_TTL_SECONDS = 600
PER_MINUTE_LIMIT = 20
PER_DAY_LIMIT = 100
MISS_LIMIT = 10
MISS_WINDOW_SECONDS = 3600
LOCK_SECONDS = 3600
FALLBACK_NAME = "Timpbills user"
# Extra claims a scan-to-pay ref may carry (see scan_to_pay_service). ``biz``
# marks a merchant ref (business plan 4.6): its ``rcp`` is a business id, so
# only the merchant branch of ``POST /transfers/p2p`` may read it.
QR_REF_CLAIMS = ("src", "qrr", "biz")


def _ref_cipher() -> Fernet:
    """Fernet keyed from SECRET_KEY with a fixed domain label, so the recipient
    id inside recipient_ref is not readable by the client."""
    digest = hashlib.sha256(b"p2p-recipient-ref:" + settings.SECRET_KEY.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def display_name(user: User) -> str:
    """The full BVN-verified name (first, middle, last as stored from the BVN
    record on the AnchorAccount), whitespace collapsed and title-cased per
    token. Falls back to the account name on file, then "Timpbills user"."""
    acct = user.anchor_account
    parts: list[str] = []
    if acct is not None:
        parts = [p for p in (acct.first_name, acct.middle_name, acct.last_name) if p]
        raw = " ".join(parts) if parts else (acct.account_name or "")
    else:
        raw = ""
    collapsed = " ".join(raw.split())
    if not collapsed:
        return FALLBACK_NAME
    return " ".join(t[:1].upper() + t[1:].lower() for t in collapsed.split())


class P2PRecipientService:
    def __init__(self, db: Session, redis, *, now=None) -> None:
        self._db = db
        self._redis = redis
        self._now = now or time.time

    # gating -----------------------------------------------------------

    def ensure_ready(self, user: User) -> None:
        """L1: caller must be on Anchor with an active account."""
        row = (
            self._db.query(Wallet.provider, AnchorAccount.status)
            .select_from(Wallet)
            .outerjoin(AnchorAccount, AnchorAccount.user_id == Wallet.user_id)
            .filter(Wallet.user_id == user.id)
            .first()
        )
        if row is None or row[0] != WalletProvider.anchor or row[1] != AnchorAccountStatus.active:
            if (row is None or row[0] == WalletProvider.paystack) and public_switch_on(self._db):
                if balance_moving(self._db, user.id):
                    raise SendingBalanceMoving()
                raise SendingFrozenUntilBvn()
            raise AccountNotReady()

    # resolution -------------------------------------------------------

    def _reachable(self, caller_id: UUID):
        return (
            self._db.query(User)
            .join(Wallet, Wallet.user_id == User.id)
            .join(AnchorAccount, AnchorAccount.user_id == User.id)
            .filter(
                User.is_active.is_(True),
                # AML Task 5a: a suspended or closed user cannot be found or paid
                # (a restricted user still receives money).
                User.access_state.notin_(NO_SIGN_IN_STATES),
                User.deleted_at.is_(None),
                User.anonymized_at.is_(None),
                Wallet.provider == WalletProvider.anchor,
                AnchorAccount.status == AnchorAccountStatus.active,
                User.id != caller_id,
            )
        )

    def reachable_users(self, caller_id: UUID):
        """Query of everyone ``caller_id`` may send to (same rule as lookup).
        Callers still apply ``anchor_enabled_for`` per row."""
        return self._reachable(caller_id)

    def _gated(self, user: User | None) -> User:
        """Phase 7 L2: a recipient outside the rollout is not reachable (the
        same neutral not-found as an unactivated account)."""
        if user is None or not anchor_enabled_for(self._db, user):
            raise RecipientNotFound()
        return user

    def resolve_by_id(self, user_id: UUID, caller_id: UUID) -> User:
        """Re-validation at send time: the same reachability rule as lookup."""
        return self._gated(self._reachable(caller_id).filter(User.id == user_id).first())

    def resolve_by_phone(self, e164: str, caller_id: UUID) -> User:
        return self._gated(self._reachable(caller_id).filter(User.phone == e164).first())

    def resolve_by_account_number(self, account_number: str, caller_id: UUID) -> User:
        return self._gated(
            self._reachable(caller_id)
            .filter(AnchorAccount.account_number == account_number)
            .first()
        )

    # signed ref -------------------------------------------------------

    def issue_ref(self, sender_id: UUID, recipient_id: UUID, *, extra: dict | None = None) -> str:
        """``extra``: QR claims only (``src``, ``qrr``, ``biz``); signed with the ref, so
        the client cannot change them. It can never override the core claims."""
        claims = {k: v for k, v in (extra or {}).items() if k in QR_REF_CLAIMS}
        return create_access_token(
            subject=str(sender_id),
            extra={
                **claims,
                "scope": REF_SCOPE,
                "rcp": _ref_cipher().encrypt(str(recipient_id).encode()).decode(),
            },
            expires_in=timedelta(seconds=REF_TTL_SECONDS),
        )

    def read_ref_claims(self, token: str, sender_id: UUID) -> tuple[UUID, dict]:
        """(recipient user id, QR claims) of a ref the sender was issued, or
        RecipientExpired. The QR claims dict is empty for a lookup ref."""
        try:
            claims = decode_token(token)
            if claims.get("scope") != REF_SCOPE or claims.get("sub") != str(sender_id):
                raise RecipientExpired()
            recipient = UUID(_ref_cipher().decrypt(claims["rcp"].encode()).decode())
        except (PyJWTError, InvalidToken, KeyError, ValueError, TypeError, AttributeError):
            raise RecipientExpired() from None
        return recipient, {k: claims[k] for k in QR_REF_CLAIMS if k in claims}

    def read_ref(self, token: str, sender_id: UUID) -> UUID:
        """The recipient user id the sender looked up, or RecipientExpired. A
        merchant ref names a business, not a person: refused here (money
        requests and favourites are for people only)."""
        recipient, claims = self.read_ref_claims(token, sender_id)
        if claims.get("biz"):
            raise RecipientNotFound()
        return recipient

    # throttles --------------------------------------------------------

    @staticmethod
    def _key(kind: str, sender_id: UUID) -> str:
        return f"p2p:lookup:{kind}:{sender_id}"

    async def _bump(self, key: str, ttl: int) -> int:
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, ttl, nx=True)
            n, _ = await pipe.execute()
        return int(n)

    async def check_throttles(self, sender_id: UUID) -> None:
        """Raise LookupLimit if locked or over the minute or day counters."""
        if await self._redis.exists(self._key("lock", sender_id)):
            raise LookupLimit()
        if await self._bump(self._key("min", sender_id), 60) > PER_MINUTE_LIMIT:
            raise LookupLimit()
        if await self._bump(self._key("day", sender_id), 86400) > PER_DAY_LIMIT:
            raise LookupLimit()

    async def charge_day(self, sender_id: UUID, units: int) -> None:
        """Count ``units`` more names against the day budget, for one call that
        answered with more than one. Raises nothing: the next check does."""
        if units > 0:
            key = self._key("day", sender_id)
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.incrby(key, units)
                pipe.expire(key, 86400, nx=True)
                await pipe.execute()

    async def record_miss(self, sender_id: UUID) -> None:
        """Rolling-hour miss window; the 10th miss locks lookups for an hour.
        A hit never touches it."""
        key = self._key("miss", sender_id)
        now = self._now()
        await self._redis.zremrangebyscore(key, 0, now - MISS_WINDOW_SECONDS)
        await self._redis.zadd(key, {uuid4().hex: now})
        await self._redis.expire(key, MISS_WINDOW_SECONDS)
        if await self._redis.zcard(key) >= MISS_LIMIT:
            await self._redis.set(self._key("lock", sender_id), "1", ex=LOCK_SECONDS)

    # orchestration ----------------------------------------------------

    async def lookup(self, sender: User, type_: str, value: str) -> dict:
        """value is already normalised by the request schema. Fails closed
        (PaymentsUnavailable) when Redis is down."""
        try:
            await self.check_throttles(sender.id)
            try:
                if type_ == "phone":
                    found = self.resolve_by_phone(value, sender.id)
                else:
                    found = self.resolve_by_account_number(value, sender.id)
            except RecipientNotFound:
                await self.record_miss(sender.id)
                log.info("p2p lookup outcome=miss sender=%s", sender.id)
                raise
        except RedisError as exc:
            log.error("p2p lookup throttle unavailable err=%s", type(exc).__name__)
            raise PaymentsUnavailable("p2p lookup throttle unavailable") from None
        log.info("p2p lookup outcome=hit sender=%s", sender.id)
        return {
            "recipient_ref": self.issue_ref(sender.id, found.id),
            "name": display_name(found),
            "expires_in": REF_TTL_SECONDS,
        }
