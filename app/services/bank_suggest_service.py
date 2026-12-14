"""Which bank is a typed account number at? (suggestions on "Send to bank")

Anchor offers a bank list and a name enquiry, nothing that guesses. So we
narrow the banks first and name check only a few:

* commercial banks: the NUBAN check digit rules out about nine in ten;
* phone style numbers: OPay, PalmPay and Moniepoint are always tried;
* the caller's own past banks come first.

A name enquiry answers with the account holder's name, so this could be used to
harvest names. Guards: its own per user limits on top of the shared lookup
throttles of ``POST /transfers/bank/resolve`` (every name returned counts
there), a miss lock, a platform wide daily ceiling, at most ``MAX_ENQUIRIES``
enquiries per number, and nothing for a user who may not send money. Answers
are cached per user, encrypted, under a keyed hash, no longer than the ref
they turn into lives. Logs carry counts and the sender id only: never a number
or a name.

Off unless the app setting ``bank_suggest_enabled`` is true. The Anchor sandbox
returns a name for ANY number, so on a sandbox the answers mean nothing.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models.user import User
from app.integrations.anchor.errors import AnchorError
from app.services.anchor_money_errors import PaymentsUnavailable
from app.services.app_setting_service import AppSettingService
from app.services.bank_transfer_lookup_service import (
    BENEFICIARY_TTL_SECONDS,
    BankTransferLookupService,
)
from app.services.frequent_banks_service import frequent_banks
from app.services.own_bank import find_own_account, own_bank_code
from app.services.p2p_errors import LookupLimit, RecipientNotFound
from app.services.p2p_recipient_service import (
    REF_TTL_SECONDS,
    P2PRecipientService,
    display_name,
)
from app.services.user_access_errors import NO_MONEY_OUT_STATES

SUGGEST_SWITCH = "bank_suggest_enabled"
MAX_ENQUIRIES = 5
PER_MINUTE_LIMIT = 5
PER_DAY_LIMIT = 30
MISS_LIMIT = 10
MISS_WINDOW_SECONDS = 3600
GLOBAL_ENQUIRIES_PER_DAY = 5000
_CEILING_WARN_AT = 0.8
CACHE_TTL_SECONDS = BENEFICIARY_TTL_SECONDS
ENQUIRY_BUDGET_SECONDS = 8.0
_CONCURRENCY = 3
_MAX_HISTORY_GUESSES = 2

OPAY_CODE = "100004"
PALMPAY_CODE = "100033"
# NIP 090405 is Moniepoint MFB. Anchor's sandbox still lists it under its old
# name (ROLEZ), so a listed name containing "moniepoint" wins over the code.
MONIEPOINT_CODE = "090405"

# NIP code (Anchor's list) -> the three digit CBN code inside a NUBAN check
# digit. Commercial, merchant and non interest banks only: wallets and most
# microfinance banks have no usable check digit. Order is the order tried.
NIP_TO_CBN: dict[str, str] = {
    "000013": "058",  # GTBank
    "000014": "044",  # Access
    "000015": "057",  # Zenith
    "000016": "011",  # First Bank
    "000004": "033",  # UBA
    "000007": "070",  # Fidelity
    "000003": "214",  # FCMB
    "000018": "032",  # Union
    "000012": "221",  # Stanbic IBTC
    "000001": "232",  # Sterling
    "000017": "035",  # Wema
    "000010": "050",  # Ecobank
    "000008": "076",  # Polaris
    "000005": "063",  # Access (former Diamond accounts)
    "000002": "082",  # Keystone
    "000011": "215",  # Unity
    "000023": "101",  # Providus
    "000006": "301",  # Jaiz
    "000025": "102",  # Titan Trust
    "000027": "103",  # Globus
    "000022": "100",  # SunTrust
    "000026": "302",  # TAJ
    "000021": "068",  # Standard Chartered
    "000009": "023",  # Citibank
}

_PHONE_STYLE = re.compile(r"(?:70|80|81|90|91)[0-9]{8}")
_WEIGHTS = (3, 7, 3) * 5


def is_phone_style(account_number: str) -> bool:
    """A Nigerian mobile number without its leading zero, as OPay, PalmPay and
    Moniepoint number their accounts."""
    return _PHONE_STYLE.fullmatch(account_number) is not None


def nuban_check_digit_ok(cbn_code: str, account_number: str) -> bool:
    """CBN NUBAN standard: the tenth digit checks the bank code and the nine
    digit serial (the three digit code is padded to six with leading zeros)."""
    digits = f"{cbn_code:0>6}{account_number[:9]}"
    total = sum(int(d) * w for d, w in zip(digits, _WEIGHTS, strict=True))
    return (10 - total % 10) % 10 == int(account_number[9])


def candidate_codes(
    account_number: str, banks: Mapping[str, str], frequent: Iterable[str]
) -> list[str]:
    """NIP codes worth a name enquiry for this number, best first, at most
    ``MAX_ENQUIRIES``. ``banks`` is the live list as ``{code: name}`` and
    ``frequent`` the caller's own banks, most used first."""

    def possible(code: str) -> bool:
        cbn = NIP_TO_CBN.get(code)
        return cbn is None or nuban_check_digit_ok(cbn, account_number)

    wallets: list[str] = []
    if is_phone_style(account_number):
        moniepoint = next(
            (c for c, n in banks.items() if "moniepoint" in n.lower()), MONIEPOINT_CODE
        )
        wallets = [OPAY_CODE, PALMPAY_CODE, moniepoint]
    checked = [c for c, cbn in NIP_TO_CBN.items() if nuban_check_digit_ok(cbn, account_number)]
    history = [c for c in frequent if possible(c)][:_MAX_HISTORY_GUESSES]
    ordered = dict.fromkeys([*history, *wallets, *checked])
    return [c for c in ordered if c in banks][:MAX_ENQUIRIES]


def _cache_cipher() -> Fernet:
    digest = hashlib.sha256(b"bank-suggest-cache:" + settings.SECRET_KEY.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _cache_key(sender_id: UUID, bank_code: str, account_number: str) -> str:
    """Per user, so a fast answer never says that someone else looked up this
    number."""
    mac = hmac.new(
        settings.SECRET_KEY.encode(),
        f"bank-suggest:{sender_id}:{bank_code}:{account_number}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"bank:suggest:enq:{mac}"


class BankSuggestService:
    def __init__(self, db: Session, client, redis, *, now=None) -> None:
        self._db = db
        self._client = client
        self._redis = redis
        self._lookup = BankTransferLookupService(db, client, redis)
        self._p2p = P2PRecipientService(db, redis, now=now)
        self._now = now or (lambda: datetime.now(UTC).timestamp())

    def enabled(self) -> bool:
        return AppSettingService(db=self._db).get_bool(SUGGEST_SWITCH, default=False)

    async def suggest(self, sender: User, account_number: str) -> list[dict]:
        """``[{route, bank_code, bank_name, ...}]``, possibly empty. Raises
        ``LookupLimit`` or ``PaymentsUnavailable`` (Redis or bank list down)."""
        if sender.access_state in NO_MONEY_OUT_STATES:
            return []  # they cannot send, so there is nothing to suggest
        try:
            await self._throttle(sender.id)
            banks = {b["code"]: b["name"] for b in await self._lookup.banks()}
            own = self._own_route(sender, account_number, banks)
            if own is not None:
                log.info("bank suggest outcome=own matches=%d sender=%s", len(own), sender.id)
                return own
            frequent = [b["code"] for b in frequent_banks(self._db, sender.id, _rows(banks), 5)]
            codes = [
                c
                for c in candidate_codes(account_number, banks, frequent)
                if find_own_account(self._db, c, account_number) is None
            ]
            answers = await self._enquire_all(sender.id, codes, account_number)
            found = [
                self._bank_row(sender.id, code, account_number, answers[code])
                for code in codes
                if answers.get(code)
            ]
            if codes and len(answers) == len(codes) and not found:
                await self._record_miss(sender.id)
            await self._p2p.charge_day(sender.id, len(found) - 1)
        except RedisError as exc:
            log.error("bank suggest unavailable err=%s", type(exc).__name__)
            raise PaymentsUnavailable("bank suggest throttle unavailable") from None
        log.info(
            "bank suggest tried=%d answered=%d matches=%d sender=%s",
            len(codes),
            len(answers),
            len(found),
            sender.id,
        )
        return found

    # guards -----------------------------------------------------------------

    async def _throttle(self, sender_id: UUID) -> None:
        """Suggestion limits first, so a refused call leaves the shared lookup
        budget alone; then that shared budget (one unit per number)."""
        if await self._redis.exists(f"bank:suggest:lock:{sender_id}"):
            raise LookupLimit()
        if await self._bump(f"bank:suggest:min:{sender_id}", 60) > PER_MINUTE_LIMIT:
            raise LookupLimit()
        if await self._bump(f"bank:suggest:day:{sender_id}", 86400) > PER_DAY_LIMIT:
            raise LookupLimit()
        await self._p2p.check_throttles(sender_id)

    async def _bump(self, key: str, ttl: int, by: int = 1) -> int:
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.incrby(key, by)
            pipe.expire(key, ttl, nx=True)
            n, _ = await pipe.execute()
        return int(n)

    async def _record_miss(self, sender_id: UUID) -> None:
        """A number no candidate bank knows. Ten in an hour turn suggestions off
        for this user for an hour; sending by picking the bank still works."""
        key = f"bank:suggest:miss:{sender_id}"
        if await self._bump(key, MISS_WINDOW_SECONDS) >= MISS_LIMIT:
            await self._redis.set(f"bank:suggest:lock:{sender_id}", "1", ex=MISS_WINDOW_SECONDS)

    async def _within_global_ceiling(self, wanted: int) -> bool:
        day = datetime.fromtimestamp(self._now(), UTC).strftime("%Y%m%d")
        total = await self._bump(f"bank:suggest:global:{day}", 172800, wanted)
        warn_at = int(GLOBAL_ENQUIRIES_PER_DAY * _CEILING_WARN_AT)
        if total - wanted < warn_at <= total:
            log.warning("bank suggest global ceiling nearly reached total=%d", total)
        if total > GLOBAL_ENQUIRIES_PER_DAY:
            log.error("bank suggest global ceiling reached total=%d", total)
            return False
        return True

    # our own accounts -------------------------------------------------------

    def _own_route(
        self, sender: User, account_number: str, banks: Mapping[str, str]
    ) -> list[dict] | None:
        """A Timpbills account number is the free route and costs no enquiry.
        [] for the caller's own number. None when there is no such route, also
        for an account that cannot be paid: that one then behaves like an
        unknown number (our own bank is never name checked for it)."""
        code = own_bank_code()
        row = find_own_account(self._db, code, account_number)
        if row is None:
            return None
        if row.user_id == sender.id:
            return []
        try:
            found = self._p2p.resolve_by_id(row.user_id, sender.id)
        except RecipientNotFound:
            return None
        return [
            {
                "route": "timpbills",
                "bank_code": code,
                "bank_name": banks.get(code, "Timpbills"),
                "recipient_ref": self._p2p.issue_ref(sender.id, found.id),
                "name": display_name(found),
                "expires_in": REF_TTL_SECONDS,
            }
        ]

    # name enquiries ---------------------------------------------------------

    async def _enquire_all(
        self, sender_id: UUID, codes: list[str], account_number: str
    ) -> dict[str, dict]:
        """``{code: {"name", "bank"} | {}}`` for every code that answered ({} is
        "no such account"). A code that errored or ran out of time is absent."""
        answers: dict[str, dict] = {}
        missing: list[str] = []
        for code in codes:
            cached = await self._read_cache(sender_id, code, account_number)
            if cached is None:
                missing.append(code)
            else:
                answers[code] = cached
        if not missing or not await self._within_global_ceiling(len(missing)):
            return answers

        gate = asyncio.Semaphore(_CONCURRENCY)

        async def ask(code: str) -> None:
            async with gate:
                try:
                    detail = await self._client.verify_account(code, account_number)
                except AnchorError as exc:
                    log.warning("bank suggest enquiry failed status=%s", exc.status)
                    return
                answer = {"name": detail.account_name, "bank": detail.bank_name} if detail else {}
                answers[code] = answer
                await self._write_cache(sender_id, code, account_number, answer)

        tasks = [asyncio.create_task(ask(code)) for code in missing]
        done, pending = await asyncio.wait(tasks, timeout=ENQUIRY_BUDGET_SECONDS)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            task.result()  # a RedisError from a cache write surfaces here
        return answers

    async def _read_cache(self, sender_id: UUID, code: str, account_number: str) -> dict | None:
        raw = await self._redis.get(_cache_key(sender_id, code, account_number))
        if not raw:
            return None
        try:
            data = json.loads(_cache_cipher().decrypt(str(raw).encode()).decode())
        except (InvalidToken, ValueError):
            return None
        return data if isinstance(data, dict) else None

    async def _write_cache(
        self, sender_id: UUID, code: str, account_number: str, answer: dict
    ) -> None:
        blob = _cache_cipher().encrypt(json.dumps(answer).encode()).decode()
        key = _cache_key(sender_id, code, account_number)
        await self._redis.set(key, blob, ex=CACHE_TTL_SECONDS)

    def _bank_row(self, sender_id: UUID, code: str, account_number: str, answer: dict) -> dict:
        return {
            "route": "bank",
            "bank_code": code,
            "bank_name": answer["bank"],
            "beneficiary_ref": self._lookup.issue_beneficiary_ref(
                sender_id, code, account_number, answer["name"], answer["bank"]
            ),
            "account_name": answer["name"],
            "expires_in": BENEFICIARY_TTL_SECONDS,
        }


def _rows(banks: Mapping[str, str]) -> list[dict]:
    return [{"code": c, "name": n} for c, n in banks.items()]
