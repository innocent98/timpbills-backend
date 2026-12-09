"""Bank list and account resolve for transfers to a bank account (L9, L10, L21).

``resolve`` routes a typed number in one call: a number that is one of our
account rows at that bank (``app.services.own_bank``) and is reachable goes
the free book route with a phase 5 ``recipient_ref`` (ours but unreachable is
a neutral not-found, never a NIP send); anything else gets a name enquiry and a signed
``beneficiary_ref`` for the NIP route. It shares the phase 5 lookup throttles
so the bank route cannot be used to get around P2P enumeration limits. Logs
carry outcome and route only: never an account number or a name.
"""

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from jwt import PyJWTError
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.core.security import create_access_token, decode_token
from app.db.models.user import User
from app.integrations.anchor.errors import AnchorError
from app.services.anchor_money_errors import PaymentsUnavailable, SelfTransfer
from app.services.own_bank import find_own_account
from app.services.p2p_errors import (
    BankAccountNotFound,
    BankNotSupported,
    BeneficiaryExpired,
    RecipientNotFound,
)
from app.services.p2p_recipient_service import (
    REF_TTL_SECONDS,
    P2PRecipientService,
    display_name,
)

BENEFICIARY_SCOPE = "bank-beneficiary"
BENEFICIARY_TTL_SECONDS = 600
BANKS_KEY = "anchor:banks:v1"
BANKS_STALE_KEY = "anchor:banks:stale"
BANKS_TTL_SECONDS = 86400
_NUBAN = re.compile(r"[0-9]{10}")


@dataclass(frozen=True)
class BeneficiaryRef:
    """The account the user saw and confirmed. Never logged."""

    bank_code: str
    account_number: str
    account_name: str
    bank_name: str


def _ben_cipher() -> Fernet:
    """Fernet keyed from SECRET_KEY with its own domain label, so the account
    details inside beneficiary_ref are not readable by the client."""
    digest = hashlib.sha256(b"bank-beneficiary-ref:" + settings.SECRET_KEY.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


class BankTransferLookupService:
    def __init__(self, db: Session, client, redis) -> None:
        self._db = db
        self._client = client
        self._redis = redis
        self._p2p = P2PRecipientService(db, redis)

    # bank list ----------------------------------------------------------

    async def banks(self) -> list[dict]:
        """``[{code, name}]`` sorted by name. Redis for 24 hours; on an Anchor
        outage the last copy is served; with no copy at all, 503."""
        cached = await self._read_banks(BANKS_KEY)
        if cached is not None:
            return cached
        try:
            fresh = await self._client.list_banks()
        except AnchorError as exc:
            stale = await self._read_banks(BANKS_STALE_KEY)
            if stale is not None:
                log.warning("bank list served stale err=%s", type(exc).__name__)
                return stale
            log.error("bank list unavailable err=%s", type(exc).__name__)
            raise PaymentsUnavailable("bank list unavailable") from None
        banks = sorted(({"code": b.code, "name": b.name} for b in fresh), key=lambda b: b["name"])
        await self._write_banks(banks)
        return banks

    async def _read_banks(self, key: str) -> list[dict] | None:
        try:
            raw = await self._redis.get(key)
        except RedisError:
            return None
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, list) else None

    async def _write_banks(self, banks: list[dict]) -> None:
        payload = json.dumps(banks)
        try:
            await self._redis.set(BANKS_KEY, payload, ex=BANKS_TTL_SECONDS)
            await self._redis.set(BANKS_STALE_KEY, payload)  # no expiry: the outage copy
        except RedisError:
            log.warning("bank list cache write failed")

    # beneficiary ref ------------------------------------------------------

    def issue_beneficiary_ref(
        self,
        sender_id: UUID,
        bank_code: str,
        account_number: str,
        account_name: str,
        bank_name: str,
    ) -> str:
        claims = {
            "bank_code": bank_code,
            "account_number": account_number,
            "account_name": account_name,
            "bank_name": bank_name,
        }
        return create_access_token(
            subject=str(sender_id),
            extra={
                "scope": BENEFICIARY_SCOPE,
                "ben": _ben_cipher().encrypt(json.dumps(claims).encode()).decode(),
            },
            expires_in=timedelta(seconds=BENEFICIARY_TTL_SECONDS),
        )

    def read_beneficiary_ref(self, token: str, sender_id: UUID) -> BeneficiaryRef:
        """The account the sender resolved, or BeneficiaryExpired."""
        try:
            claims = decode_token(token)
            if claims.get("scope") != BENEFICIARY_SCOPE or claims.get("sub") != str(sender_id):
                raise BeneficiaryExpired()
            data = json.loads(_ben_cipher().decrypt(claims["ben"].encode()).decode())
            return BeneficiaryRef(
                bank_code=data["bank_code"],
                account_number=data["account_number"],
                account_name=data["account_name"],
                bank_name=data["bank_name"],
            )
        except (PyJWTError, InvalidToken, KeyError, ValueError, TypeError, AttributeError):
            raise BeneficiaryExpired() from None

    # resolve ----------------------------------------------------------------

    async def resolve(self, sender: User, bank_code: str, account_number: str) -> dict:
        """L9 order: 10 ASCII digits, throttles, bank code in the list, own
        account, free Timpbills route, then name enquiry. Fails closed
        (PaymentsUnavailable) when Redis or Anchor cannot answer."""
        if not _NUBAN.fullmatch(account_number):
            log.info("bank resolve outcome=invalid route=none sender=%s", sender.id)
            raise BankAccountNotFound()
        try:
            await self._p2p.check_throttles(sender.id)
            known = {b["code"] for b in await self.banks()}
            if bank_code not in known:
                log.info("bank resolve outcome=unknown_bank route=none sender=%s", sender.id)
                raise BankNotSupported()
            row = find_own_account(self._db, bank_code, account_number)
            if row is not None:
                if row.user_id == sender.id:
                    log.info("bank resolve outcome=self route=none sender=%s", sender.id)
                    raise SelfTransfer()
                try:
                    found = self._p2p.resolve_by_id(row.user_id, sender.id)
                except RecipientNotFound:
                    # Ours but not reachable (frozen, pending, closed, outside
                    # the rollout): the same neutral answer, never a paid NIP send.
                    log.info("bank resolve outcome=unreachable route=none sender=%s", sender.id)
                    raise BankAccountNotFound() from None
                log.info("bank resolve outcome=hit route=timpbills sender=%s", sender.id)
                return {
                    "route": "timpbills",
                    "recipient_ref": self._p2p.issue_ref(sender.id, found.id),
                    "name": display_name(found),
                    "expires_in": REF_TTL_SECONDS,
                }
            return await self._name_enquiry(sender, bank_code, account_number)
        except RedisError as exc:
            log.error("bank resolve throttle unavailable err=%s", type(exc).__name__)
            raise PaymentsUnavailable("bank resolve throttle unavailable") from None

    async def _name_enquiry(self, sender: User, bank_code: str, account_number: str) -> dict:
        try:
            detail = await self._client.verify_account(bank_code, account_number)
        except AnchorError as exc:
            log.error("bank resolve outcome=anchor_error route=bank err=%s", type(exc).__name__)
            raise PaymentsUnavailable("name enquiry unavailable") from None
        if detail is None:
            await self._p2p.record_miss(sender.id)
            log.info("bank resolve outcome=miss route=bank sender=%s", sender.id)
            raise BankAccountNotFound()
        log.info("bank resolve outcome=hit route=bank sender=%s", sender.id)
        return {
            "route": "bank",
            "beneficiary_ref": self.issue_beneficiary_ref(
                sender.id, bank_code, account_number, detail.account_name, detail.bank_name
            ),
            "account_name": detail.account_name,
            "bank_name": detail.bank_name,
            "expires_in": BENEFICIARY_TTL_SECONDS,
        }
