"""Scan to pay: make "my code" and request codes, and resolve a scanned code
to the phase 5 ``recipient_ref``. No money moves here: the payer pays with
``POST /transfers/p2p`` (PIN token, idempotency, tier limits and AML gates
unchanged). Logs carry the outcome and the caller id only, never a code or a
payee. Plan: docs/superpowers/plans/2026-12-10-scan-to-pay.md.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from redis.exceptions import RedisError

from app.core.logger import log
from app.db.models.user import User
from app.services.anchor_money_errors import AmountTooLow, PaymentsUnavailable, SelfTransfer
from app.services.money_request_service import MAX_REQUEST_AMOUNT
from app.services.outbound_limit_service import MIN_TRANSFER
from app.services.p2p_errors import RecipientNotFound, ScanAmountTooHigh
from app.services.p2p_recipient_service import REF_TTL_SECONDS, P2PRecipientService, display_name
from app.services.scan_code import (
    KIND_REQUEST,
    KIND_STATIC,
    ScanCodeExpired,
    ScanCodeInvalid,
    open_code,
    qr_text,
    seal_request,
    seal_static,
)

REQUEST_CODE_TTL_SECONDS = 900  # S4: 15 minutes
MAX_SCAN_AMOUNT = MAX_REQUEST_AMOUNT  # N12, N5,000,000


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z") if dt else None


class ScanToPayService:
    def __init__(self, recipients: P2PRecipientService, *, now=None) -> None:
        self._recipients = recipients
        self._now = now or (lambda: datetime.now(UTC))

    def my_code(self, user: User) -> dict:
        """The caller's static code. The caller must be able to receive."""
        self._recipients.ensure_ready(user)
        code = seal_static(user.id)
        return {
            "kind": KIND_STATIC,
            "code": code,
            "qr_text": qr_text(code),
            "name": display_name(user),
            "amount": None,
            "expires_at": None,
        }

    def request_code(self, user: User, amount: Decimal) -> dict:
        """A 15 minute code asking for ``amount`` (N50 to N5,000,000)."""
        self._recipients.ensure_ready(user)
        amount = Decimal(amount).quantize(Decimal("0.01"))
        if amount < MIN_TRANSFER:
            raise AmountTooLow()
        if amount > MAX_SCAN_AMOUNT:
            raise ScanAmountTooHigh()
        # Whole seconds: the code stores unix seconds.
        expires_at = (self._now() + timedelta(seconds=REQUEST_CODE_TTL_SECONDS)).replace(
            microsecond=0
        )
        code = seal_request(user.id, amount, expires_at)
        log.info("scan request code issued user=%s", user.id)
        return {
            "kind": KIND_REQUEST,
            "code": code,
            "qr_text": qr_text(code),
            "name": display_name(user),
            "amount": amount,
            "expires_at": _iso(expires_at),
        }

    async def resolve(self, payer: User, text: str) -> dict:
        """A scanned code to a ``recipient_ref`` bound to the payer. Spends the
        lookup budget (S6); no outcome feeds the miss lock. Fails closed when
        Redis is down."""
        rec = self._recipients
        try:
            await rec.check_throttles(payer.id)
            try:
                scanned = open_code(text, now=self._now())
            except (ScanCodeInvalid, ScanCodeExpired) as exc:
                log.info("scan resolve outcome=%s payer=%s", type(exc).__name__, payer.id)
                raise
            if scanned.user_id == payer.id:
                log.info("scan resolve outcome=self payer=%s", payer.id)
                raise SelfTransfer()
            try:
                payee = rec.resolve_by_id(scanned.user_id, payer.id)
            except RecipientNotFound:
                # Not a lookup miss: only the server mints codes, so a sealed
                # code cannot enumerate anyone, and counting it would let one
                # stale sticker lock the payer out of lookup for an hour.
                log.info("scan resolve outcome=unreachable payer=%s", payer.id)
                raise
        except RedisError as exc:
            log.error("scan resolve throttle unavailable err=%s", type(exc).__name__)
            raise PaymentsUnavailable("scan resolve throttle unavailable") from None
        log.info("scan resolve outcome=hit kind=%s payer=%s", scanned.kind, payer.id)
        return {
            "recipient_ref": rec.issue_ref(payer.id, payee.id),
            "name": display_name(payee),
            "kind": scanned.kind,
            "amount": scanned.amount,
            "code_expires_at": _iso(scanned.expires_at),
            "expires_in": REF_TTL_SECONDS,
        }
