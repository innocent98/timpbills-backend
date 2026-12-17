"""Betting funding (Sogo bills): operators, account verification, limits."""

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.core.pii_crypto import PiiCryptoNotConfigured, blind_index
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.integrations.sogo.errors import SogoPermanentError, SogoTemporaryError
from app.services.anchor_money_errors import LimitExceeded
from app.services.outbound_limit_service import OutboundLimitService

# Sogo's operator slugs (bills catalogue, type "betting"), 2026-12-09.
ALL_PROVIDERS: dict[str, str] = {
    "1xbet": "1xBet",
    "bangbet": "BangBet",
    "bet9ja": "Bet9ja",
    "betking": "BetKing",
    "betland": "Betland",
    "betlion": "BetLion",
    "betway": "Betway",
    "cloudbet": "Cloudbet",
    "livescorebet": "LiveScoreBet",
    "merrybet": "MerryBet",
    "naijabet": "NaijaBet",
    "nairabet": "NairaBet",
    "sportybet": "SportyBet",
    "supabet": "SupaBet",
}

_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9]{3,30}$")
_NG_MOBILE_NO_ZERO_RE = re.compile(r"[789][01]\d{8}")
_VELOCITY_STATUSES = (
    TransactionStatus.pending,
    TransactionStatus.processing,
    TransactionStatus.success,
)
SHARED_ACCOUNT_THRESHOLD = 3  # distinct users funding one account in 24 hours


class UnknownBettingProvider(Exception):
    """Operator not offered (not a Sogo slug, or hidden by the allow list)."""


class InvalidBettingAccount(Exception):
    """The account id has the wrong shape, or Sogo does not know it."""


class BettingAccountNotVerified(Exception):
    """No fresh verification for this user, operator and account."""


class BettingProviderUnavailable(Exception):
    """Sogo could not answer (or refused our key): not the user's fault."""


class BettingPurchaseInProgress(Exception):
    """Another betting funding by this user holds the purchase lock."""


class BettingLockUnavailable(Exception):
    """Redis failed while taking the purchase lock; fail closed."""


class BettingLimitExceeded(Exception):
    """``reason``: min_amount | per_tx | daily_amount | daily_count | account_age |
    underage | dob_missing | daily_total."""

    def __init__(self, reason: str, *, limit: Decimal | None = None) -> None:
        self.reason = reason
        self.limit = limit
        super().__init__(reason)


@dataclass(frozen=True)
class BettingProvider:
    slug: str
    name: str
    init: str


@dataclass(frozen=True)
class VerifiedBetAccount:
    provider: str
    account_id: str
    account_name: str
    min_amount: Decimal | None


def normalise_account_id(raw: str, provider: str | None = None) -> str:
    value = (raw or "").strip()
    if not _ACCOUNT_RE.match(value):
        raise InvalidBettingAccount("Enter a valid betting account ID.")
    # SportyBet's ID is the phone number, shown there without the leading 0;
    # Sogo refuses it unless the 0 is put back.
    if provider == "sportybet" and _NG_MOBILE_NO_ZERO_RE.fullmatch(value):
        value = f"0{value}"
    return value


def account_fingerprint(provider: str, account_id: str) -> str:
    """Keyed hash of operator plus account id: lets us spot one account funded
    by many users without ever storing the id in a searchable form."""
    value = f"betting|{provider}|{account_id}"
    try:
        return blind_index(value)
    except PiiCryptoNotConfigured:
        return hmac.new(
            settings.SECRET_KEY.encode("utf-8"), value.encode("utf-8"), hashlib.sha256
        ).hexdigest()


def mask_account_id(account_id: str) -> str:
    """Last four characters only."""
    tail = account_id[-4:]
    return f"{'*' * max(len(account_id) - len(tail), 0)}{tail}"


def _age_years(born: date, today: date) -> int:
    years = today.year - born.year
    if (today.month, today.day) < (born.month, born.day):
        years -= 1
    return years


def check_age(user: User, *, today: date | None = None) -> None:
    """18 or over, from the date of birth on file (N5)."""
    born = user.date_of_birth
    if born is None:
        raise BettingLimitExceeded("dob_missing")
    if _age_years(born, today or datetime.now(UTC).date()) < settings.BETTING_MIN_AGE_YEARS:
        raise BettingLimitExceeded("underage")


def check_account_age(user: User) -> None:
    """No betting in the first ``BETTING_MIN_ACCOUNT_AGE_HOURS`` of an account."""
    created = user.created_at
    if created is None:
        return
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    if datetime.now(UTC) - created < timedelta(hours=settings.BETTING_MIN_ACCOUNT_AGE_HOURS):
        raise BettingLimitExceeded("account_age")


def is_known_minor(user: User, *, today: date | None = None) -> bool:
    """True only when the date of birth on file says under 18 (unknown is not
    a minor here: the verify step refuses with ``dob_missing`` instead)."""
    born = user.date_of_birth
    if born is None:
        return False
    return _age_years(born, today or datetime.now(UTC).date()) < settings.BETTING_MIN_AGE_YEARS


class BettingService:
    def __init__(self, db: Session, redis: Redis, sogo) -> None:
        self._db = db
        self._redis = redis
        self._sogo = sogo

    # ── operators ────────────────────────────────────────────────────────
    @staticmethod
    def _provider(slug: str) -> BettingProvider:
        return BettingProvider(
            slug=slug, name=ALL_PROVIDERS[slug], init=ALL_PROVIDERS[slug][:2].upper()
        )

    def list_providers(self) -> list[BettingProvider]:
        """Featured operators first (the app's six tiles, in order), then the
        rest alphabetically. The allow list hides any of them."""
        allowed = settings.betting_allowed_providers()
        slugs = [s for s in ALL_PROVIDERS if not allowed or s in allowed]
        featured = [s for s in settings.betting_featured_providers() if s in slugs]
        rest = sorted(
            (s for s in slugs if s not in featured), key=lambda s: ALL_PROVIDERS[s].lower()
        )
        return [self._provider(s) for s in [*featured, *rest]]

    def require_provider(self, slug: str) -> BettingProvider:
        slug = (slug or "").strip().lower()
        if slug not in ALL_PROVIDERS:
            raise UnknownBettingProvider(slug)
        allowed = settings.betting_allowed_providers()
        if allowed and slug not in allowed:
            raise UnknownBettingProvider(slug)
        return self._provider(slug)

    @staticmethod
    def config() -> dict:
        return {
            "min_amount": str(settings.BETTING_MIN_NGN.quantize(Decimal("1"))),
            "max_amount": str(settings.BETTING_MAX_PER_TX_NGN.quantize(Decimal("1"))),
            "quick_amounts": [500, 1000, 2000, 5000],
            "fee": str(settings.BETTING_FEE_NGN),
            "age_notice": "18+",
            "play_note": "Play for fun and only stake what you can afford to lose.",
        }

    # ── verify ───────────────────────────────────────────────────────────
    def _marker_key(self, user: User, provider: str, fp: str) -> str:
        return f"betting:verified:{user.id}:{provider}:{fp}"

    async def verify_account(
        self, user: User, provider_slug: str, raw_account_id: str
    ) -> VerifiedBetAccount:
        provider = self.require_provider(provider_slug)
        account_id = normalise_account_id(raw_account_id, provider.slug)
        check_age(user)
        check_account_age(user)  # also stops a fresh account harvesting holder names
        fp = account_fingerprint(provider.slug, account_id)
        cached = await self._read_marker(user, provider.slug, fp, account_id)
        if cached is not None:
            return cached
        try:
            acct = await self._sogo.bet_verify_account(
                provider=provider.slug, account_id=account_id
            )
        except SogoPermanentError as exc:
            if exc.http_status in (400, 404, 422) and exc.code not in _SCOPE_CODES:
                # The user only sees "not found"; keep the reason for us (no ID).
                log.info(
                    "betting verify not found: provider=%s code=%s status=%s",
                    provider.slug,
                    exc.code,
                    exc.http_status,
                )
                raise InvalidBettingAccount(
                    "We could not find that account. Check the ID and the site."
                ) from None
            log.error(
                "betting verify refused by sogo: code=%s status=%s", exc.code, exc.http_status
            )
            raise BettingProviderUnavailable() from None
        except SogoTemporaryError as exc:
            log.warning("betting verify: sogo temporary error %s", exc)
            raise BettingProviderUnavailable() from None
        verified = VerifiedBetAccount(
            provider=provider.slug,
            account_id=account_id,
            account_name=acct.name,
            min_amount=acct.min_payable_amount,
        )
        await self._write_marker(user, fp, verified)
        return verified

    async def require_verified(
        self, user: User, provider_slug: str, raw_account_id: str
    ) -> VerifiedBetAccount:
        provider = self.require_provider(provider_slug)
        account_id = normalise_account_id(raw_account_id, provider.slug)
        fp = account_fingerprint(provider.slug, account_id)
        found = await self._read_marker(user, provider.slug, fp, account_id)
        if found is None:
            raise BettingAccountNotVerified()
        return found

    async def _read_marker(
        self, user: User, provider: str, fp: str, account_id: str
    ) -> VerifiedBetAccount | None:
        try:
            raw = await self._redis.get(self._marker_key(user, provider, fp))
        except RedisError as exc:
            log.warning("betting marker read failed: %s", type(exc).__name__)
            return None
        if raw is None:
            return None
        try:
            data = json.loads(raw)
            min_amount = data.get("min_amount")
            return VerifiedBetAccount(
                provider=provider,
                account_id=account_id,
                account_name=str(data["name"]),
                min_amount=Decimal(min_amount) if min_amount is not None else None,
            )
        except (ValueError, KeyError, TypeError, ArithmeticError):
            log.warning("betting marker unreadable; ignoring")
            return None

    async def _write_marker(self, user: User, fp: str, v: VerifiedBetAccount) -> None:
        try:
            await self._redis.set(
                self._marker_key(user, v.provider, fp),
                json.dumps(
                    {
                        "name": v.account_name,
                        "min_amount": str(v.min_amount) if v.min_amount is not None else None,
                    }
                ),
                ex=settings.BETTING_VERIFY_TTL_SECONDS,
            )
        except RedisError as exc:
            # Without the marker the purchase will refuse (409 not verified): fail closed.
            log.warning("betting marker write failed: %s", type(exc).__name__)

    # ── limits ───────────────────────────────────────────────────────────
    def check_limits(
        self, user: User, amount: Decimal, total: Decimal, *, min_amount: Decimal | None
    ) -> None:
        """Raise ``BettingLimitExceeded`` for the first rule broken. Callers run
        it inside the per-user purchase lock so two requests cannot both pass."""
        check_age(user)
        check_account_age(user)
        floor = max(settings.BETTING_MIN_NGN, min_amount or Decimal("0"))
        if amount < floor:
            raise BettingLimitExceeded("min_amount", limit=floor)
        if amount > settings.BETTING_MAX_PER_TX_NGN:
            raise BettingLimitExceeded("per_tx", limit=settings.BETTING_MAX_PER_TX_NGN)
        since = datetime.now(UTC) - timedelta(hours=24)
        spent, count = self._db.execute(
            select(func.coalesce(func.sum(Transaction.amount), 0), func.count(Transaction.id))
            .where(Transaction.user_id == user.id)
            .where(Transaction.type == TransactionType.betting_funding)
            .where(Transaction.status.in_(_VELOCITY_STATUSES))
            .where(Transaction.created_at >= since)
        ).one()
        if count >= settings.BETTING_DAILY_MAX_COUNT:
            raise BettingLimitExceeded("daily_count")
        if Decimal(spent) + total > settings.BETTING_DAILY_LIMIT_NGN:
            raise BettingLimitExceeded("daily_amount", limit=settings.BETTING_DAILY_LIMIT_NGN)
        try:
            OutboundLimitService(self._db).check(user, total)
        except LimitExceeded:
            raise BettingLimitExceeded("daily_total") from None

    def other_funders_of(self, user: User, fp: str) -> int:
        """Distinct OTHER users who funded this account in the last 24 hours."""
        since = datetime.now(UTC) - timedelta(hours=24)
        return int(
            self._db.execute(
                select(func.count(func.distinct(Transaction.user_id)))
                .where(Transaction.type == TransactionType.betting_funding)
                .where(Transaction.user_id != user.id)
                .where(Transaction.created_at >= since)
                .where(Transaction.meta["account_fp"].as_string() == fp)
            ).scalar_one()
        )


_SCOPE_CODES = frozenset({"invalid_scope", "kyc_tier_insufficient", "agent_tier_required"})
