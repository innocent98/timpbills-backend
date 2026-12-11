"""Timpbills QR (scan to pay): codes, reset, business names, request QRs and
resolve. Money never moves here: a scanned code becomes the phase 5
``recipient_ref`` and the payer pays with ``POST /transfers/p2p`` (PIN token,
idempotency, tier limits and AML gates unchanged). A request QR is claimed
around that send by ``QrRequestLedger`` so it is paid once, for its exact
amount. Logs carry outcomes and the caller id only, never a code, a payee or
a business name. Plan: docs/superpowers/plans/2026-12-10-scan-to-pay.md.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from redis.exceptions import RedisError
from sqlalchemy import exists, func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import BookDirection, BookPurpose, TransactionStatus, TransactionType
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.business import Business
from app.db.models.business_payment import BusinessPayment
from app.db.models.qr_pay import QrBusinessNameEvent, QrPaymentRequest, QrProfile, QrRequestStatus
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.services import business_settings, qr_business_name
from app.services.anchor_money_errors import (
    AmountTooLow,
    PaymentsUnavailable,
    PurchaseInFlight,
    SelfTransfer,
)
from app.services.app_setting_service import AppSettingService
from app.services.business_payment_service import SOURCE as SOURCE_MERCHANT
from app.services.business_payment_service import Payee, payable_business
from app.services.business_state import RECEIVING
from app.services.money_request_service import MAX_REQUEST_AMOUNT
from app.services.outbound_limit_service import MIN_TRANSFER
from app.services.p2p_errors import RecipientNotFound
from app.services.p2p_recipient_service import REF_TTL_SECONDS, P2PRecipientService, display_name
from app.services.qr_errors import (
    BusinessNameLimit,
    BusinessNotSet,
    MerchantNotAvailable,
    QrAmountMismatch,
    QrBusinessUnavailable,
    QrCodeInactive,
    QrRequestCancelled,
    QrRequestLimit,
    QrRequestNotFound,
    QrRequestNotOpen,
    QrRequestPaid,
    QrResetLimit,
    QrTierRequired,
    ScanAmountTooHigh,
    ScanCodeExpired,
)
from app.services.scan_code import (
    KIND_BUSINESS,
    KIND_MERCHANT,
    KIND_PERSONAL,
    KIND_REQUEST,
    MAX_EPOCH,
    ScanCodeInvalid,
    open_code,
    qr_text,
    seal_request,
    seal_static,
)

BUSINESS_SWITCH = "qr_business_enabled"  # app setting, default off
REQUEST_TTL_SECONDS = 900  # S4: 15 minutes
MAX_SCAN_AMOUNT = MAX_REQUEST_AMOUNT  # N12, N5,000,000
MAX_OPEN_REQUESTS = 10
MAX_REQUESTS_PER_DAY = 50
MAX_RESETS_PER_DAY = 5
MAX_NAME_CHANGES_PER_DAY = 5
STALE_CLAIM_SECONDS = 120  # a claim with no transaction after this is released
BUSINESS_TIER = 2
# meta.source on the sender transaction (S10)
SOURCE_PERSONAL = "qr"
SOURCE_BUSINESS = "qr_business"
SOURCE_REQUEST = "qr_request"
_SOURCES = {KIND_PERSONAL: SOURCE_PERSONAL, KIND_BUSINESS: SOURCE_BUSINESS}
QR_SOURCES = frozenset({SOURCE_PERSONAL, SOURCE_BUSINESS, SOURCE_REQUEST})
# The ``biz`` ref claim: the ref's recipient is a business id (business plan
# 4.6). Only the merchant branch of POST /transfers/p2p reads such a ref.
BIZ_CLAIM = "biz"
_FAILED_TX = (
    TransactionStatus.failed,
    TransactionStatus.refunded,
    TransactionStatus.refund_pending,
    TransactionStatus.refund_failed,
)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


class QrRequestLedger:
    """State of request QRs: settle on read, claim before a send, record the
    outcome after it. Every write commits, so no row lock is held across the
    money service's awaits (the money request R12 pattern)."""

    def __init__(self, db: Session, *, now=None) -> None:
        self._db = db
        self._now = now or (lambda: datetime.now(UTC))

    def get(self, request_id: UUID) -> QrPaymentRequest | None:
        return (
            self._db.query(QrPaymentRequest)
            .filter(QrPaymentRequest.id == request_id)
            .populate_existing()
            .first()
        )

    def settle(self, req: QrPaymentRequest) -> None:
        """Bring a row up to date (commits if it changed): a ``paying`` row
        from its transaction or the stale-claim rule, a ``pending`` row past
        its expiry to ``expired``."""
        now = self._now()
        changed = False
        if req.status == QrRequestStatus.paying:
            if req.transaction_id is None:
                found = self._find_send(req)
                if found is not None:
                    req.transaction_id = found.id
                    changed = True
            tx = self._db.get(Transaction, req.transaction_id) if req.transaction_id else None
            if tx is not None and tx.status == TransactionStatus.success:
                req.status = QrRequestStatus.paid
                req.paid_at = req.paid_at or now
                req.resolved_at = now
                changed = True
            elif (tx is not None and tx.status in _FAILED_TX) or (
                tx is None
                and req.paying_since is not None
                and _aware(req.paying_since) <= now - timedelta(seconds=STALE_CLAIM_SECONDS)
            ):
                self._unclaim(req)
                changed = True
        if req.status == QrRequestStatus.pending and _aware(req.expires_at) <= now:
            req.status = QrRequestStatus.expired
            req.resolved_at = now
            changed = True
        if changed:
            try:
                self._db.commit()
            except IntegrityError:
                # The send was linked to another request meanwhile (unique
                # transaction_id): leave this row as it is in the DB.
                self._db.rollback()

    def _find_send(self, req: QrPaymentRequest) -> Transaction | None:
        """The payer's send to the requester since the claim, for exactly the
        request amount, not already linked to another request. Covers a claim
        whose transaction was never linked (a crash between the send and
        ``record``), so a claim whose money moved is never released and paid
        twice."""
        if req.payer_id is None or req.paying_since is None:
            return None
        if req.business_id is not None:
            # A merchant request is paid into the business account: its send
            # is a business payment, never a P2P book row.
            return (
                self._db.query(Transaction)
                .join(BusinessPayment, BusinessPayment.transaction_id == Transaction.id)
                .filter(
                    Transaction.user_id == req.payer_id,
                    Transaction.type == TransactionType.p2p_sent,
                    Transaction.amount == req.amount,
                    Transaction.created_at >= req.paying_since,
                    BusinessPayment.payer_user_id == req.payer_id,
                    BusinessPayment.business_id == req.business_id,
                    ~exists().where(QrPaymentRequest.transaction_id == Transaction.id),
                )
                .order_by(Transaction.created_at.asc())
                .first()
            )
        return (
            self._db.query(Transaction)
            .join(AnchorBookTransfer, AnchorBookTransfer.transaction_id == Transaction.id)
            .filter(
                Transaction.user_id == req.payer_id,
                Transaction.type == TransactionType.p2p_sent,
                Transaction.amount == req.amount,
                Transaction.created_at >= req.paying_since,
                AnchorBookTransfer.user_id == req.payer_id,
                AnchorBookTransfer.direction == BookDirection.transfer,
                AnchorBookTransfer.purpose == BookPurpose.p2p,
                AnchorBookTransfer.counterparty_user_id == req.requester_id,
                ~exists().where(QrPaymentRequest.transaction_id == Transaction.id),
            )
            .order_by(Transaction.created_at.asc())
            .first()
        )

    def _unclaim(self, req: QrPaymentRequest) -> None:
        req.status = QrRequestStatus.pending
        req.payer_id = None
        req.paying_since = None
        req.transaction_id = None

    @staticmethod
    def refuse_if_closed(req: QrPaymentRequest, payer_id: UUID) -> None:
        """Raise the error for a request that cannot be paid now."""
        if req.status == QrRequestStatus.paid:
            raise QrRequestPaid()
        if req.status == QrRequestStatus.paying:
            if req.payer_id == payer_id:
                raise PurchaseInFlight()
            raise QrRequestPaid()
        if req.status == QrRequestStatus.cancelled:
            raise QrRequestCancelled()
        if req.status == QrRequestStatus.expired:
            raise ScanCodeExpired()

    def claim(
        self, request_id: UUID, *, payer_id: UUID, recipient_id: UUID, amount: Decimal
    ) -> QrPaymentRequest:
        """Reserve the request for this payer, or raise. Commits."""
        for _attempt in range(2):
            req = self.get(request_id)
            # A merchant request's payee is its business, any other its requester.
            if req is None or (req.business_id or req.requester_id) != recipient_id:
                raise ScanCodeInvalid()
            self.settle(req)
            if req.status != QrRequestStatus.pending:
                self.refuse_if_closed(req, payer_id)
            if Decimal(amount).quantize(Decimal("0.01")) != Decimal(req.amount).quantize(
                Decimal("0.01")
            ):
                raise QrAmountMismatch()
            now = self._now()
            won = self._db.execute(
                update(QrPaymentRequest)
                .execution_options(synchronize_session=False)
                .where(
                    QrPaymentRequest.id == request_id,
                    QrPaymentRequest.status == QrRequestStatus.pending,
                    QrPaymentRequest.expires_at > now,
                )
                .values(
                    status=QrRequestStatus.paying,
                    payer_id=payer_id,
                    paying_since=now,
                    transaction_id=None,
                    updated_at=now,
                )
            ).rowcount
            self._db.commit()
            req = self.get(request_id)
            assert req is not None
            if won == 1:
                return req
            # Lost the race (or it just expired): read again and refuse, or
            # retry once if another payer's claim was released meanwhile.
        raise QrRequestPaid()

    def release(self, request_id: UUID, payer_id: UUID) -> None:
        """Undo this payer's claim when nothing moved. If a matching send is
        found after all, settle from it instead. Commits."""
        self._db.rollback()
        req = self.get(request_id)
        if (
            req is None
            or req.status != QrRequestStatus.paying
            or req.payer_id != payer_id
            or req.transaction_id is not None
        ):
            return
        if self._find_send(req) is not None:
            self.settle(req)
            return
        self._db.execute(
            update(QrPaymentRequest)
            .execution_options(synchronize_session=False)
            .where(
                QrPaymentRequest.id == request_id,
                QrPaymentRequest.status == QrRequestStatus.paying,
                QrPaymentRequest.payer_id == payer_id,
                QrPaymentRequest.transaction_id.is_(None),
            )
            .values(
                status=QrRequestStatus.pending,
                payer_id=None,
                paying_since=None,
                updated_at=self._now(),
            )
        )
        self._db.commit()

    def record(self, request_id: UUID, payer_id: UUID, tx: Transaction) -> None:
        """Link the sender transaction; a success marks the request paid, a
        failure releases it, a pending send keeps the claim. Commits."""
        req = self.get(request_id)
        if req is None or req.payer_id != payer_id or req.status != QrRequestStatus.paying:
            return
        req.transaction_id = tx.id
        try:
            self._db.commit()
        except IntegrityError:
            # Already linked to another request (unique transaction_id): keep
            # the claim; settle or the stale rule decides it later.
            self._db.rollback()
            return
        self.settle(req)


class ScanToPayService:
    def __init__(self, db: Session, recipients: P2PRecipientService | None, *, now=None) -> None:
        """``recipients`` may be None only for the admin clear (no Redis, no
        reachability checks needed)."""
        self._db = db
        self._recipients = recipients  # type: ignore[assignment]
        self._redis = recipients._redis if recipients is not None else None
        self._now = now or (lambda: datetime.now(UTC))
        self.ledger = QrRequestLedger(db, now=self._now)

    # helpers ------------------------------------------------------------

    def _profile(self, user_id: UUID, *, create: bool = False) -> QrProfile | None:
        row = (
            self._db.query(QrProfile)
            .filter(QrProfile.user_id == user_id)
            .populate_existing()
            .first()
        )
        if row is not None or not create:
            return row
        try:
            row = QrProfile(user_id=user_id, personal_epoch=0, business_epoch=0)
            self._db.add(row)
            self._db.commit()
        except IntegrityError:  # created concurrently
            self._db.rollback()
        return self._profile(user_id)

    def business_enabled(self) -> bool:
        return AppSettingService(db=self._db).get_bool(BUSINESS_SWITCH, default=False)

    def _require_business(self, user: User) -> None:
        if not self.business_enabled():
            raise QrBusinessUnavailable()
        if user.kyc_level is None or user.kyc_level.numeric < BUSINESS_TIER:
            raise QrTierRequired()

    async def _bump(self, kind: str, user_id: UUID, limit: int, exc: Exception) -> None:
        """Daily counter in Redis; fails closed (503) when Redis is down."""
        key = f"qr:{kind}:{user_id}"
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                pipe.expire(key, 86400, nx=True)
                n, _ = await pipe.execute()
        except RedisError as err:
            log.error("qr counter unavailable err=%s", type(err).__name__)
            raise PaymentsUnavailable("qr counter unavailable") from None
        if int(n) > limit:
            raise exc

    def _code_body(self, kind: str, code: str, user: User, profile: QrProfile | None) -> dict:
        return {
            "kind": kind,
            "code": code,
            "qr_text": qr_text(code),
            "name": display_name(user),
            "business_name": profile.business_name if kind == KIND_BUSINESS and profile else None,
        }

    # personal -----------------------------------------------------------

    def my_code(self, user: User) -> dict:
        self._recipients.ensure_ready(user)
        profile = self._profile(user.id)
        epoch = profile.personal_epoch if profile else 0
        return self._code_body(
            KIND_PERSONAL, seal_static(KIND_PERSONAL, user.id, epoch), user, profile
        )

    async def reset_my_code(self, user: User) -> dict:
        self._recipients.ensure_ready(user)
        await self._bump("reset:personal", user.id, MAX_RESETS_PER_DAY, QrResetLimit())
        profile = self._profile(user.id, create=True)
        assert profile is not None
        if profile.personal_epoch >= MAX_EPOCH:
            raise QrResetLimit()
        profile.personal_epoch += 1
        self._db.commit()
        log.info("qr reset kind=personal user=%s", user.id)
        return self.my_code(user)

    # business -----------------------------------------------------------

    def business(self, user: User) -> dict:
        profile = self._profile(user.id)
        return {
            "enabled": self.business_enabled(),
            "eligible": user.kyc_level is not None and user.kyc_level.numeric >= BUSINESS_TIER,
            "business_name": profile.business_name if profile else None,
        }

    def _name_event(self, user_id: UUID, old: str | None, new: str | None, admin_id=None) -> None:
        self._db.add(
            QrBusinessNameEvent(
                user_id=user_id,
                old_name=old,
                new_name=new,
                actor="admin" if admin_id else "user",
                admin_id=admin_id,
            )
        )

    async def set_business_name(self, user: User, raw: str) -> dict:
        self._require_business(user)
        self._recipients.ensure_ready(user)
        name = qr_business_name.validate(raw)
        profile = self._profile(user.id, create=True)
        assert profile is not None
        if profile.business_name != name:
            await self._bump("name", user.id, MAX_NAME_CHANGES_PER_DAY, BusinessNameLimit())
            self._name_event(user.id, profile.business_name, name)
            profile.business_name = name
            profile.business_name_set_at = self._now()
            self._db.commit()
            log.info("qr business name set user=%s", user.id)
        return self.business(user)

    def remove_business(self, user: User) -> dict:
        """Removing the name also kills the business code (epoch bump), so a
        re-added name does not revive old stickers."""
        profile = self._profile(user.id)
        if profile is not None and profile.business_name is not None:
            self._clear_name(profile, admin_id=None)
            self._db.commit()
            log.info("qr business name removed user=%s", user.id)
        return self.business(user)

    def _clear_name(self, profile: QrProfile, *, admin_id) -> str | None:
        old = profile.business_name
        self._name_event(profile.user_id, old, None, admin_id=admin_id)
        profile.business_name = None
        profile.business_name_set_at = None
        # Saturates, never wraps (a wrap would revive old stickers). Removal
        # needs a name, and setting one is capped at 5 a day, so the cap is
        # out of reach in practice.
        profile.business_epoch = min(profile.business_epoch + 1, MAX_EPOCH)
        return old

    def admin_clear_business_name(self, user_id: UUID, admin_id: UUID) -> str | None:
        """Flushes, does not commit (the caller adds the admin audit row and
        commits once). Returns the old name, or None when there was none."""
        profile = self._profile(user_id)
        if profile is None or profile.business_name is None:
            return None
        old = self._clear_name(profile, admin_id=admin_id)
        self._db.flush()
        return old

    def business_code(self, user: User) -> dict:
        self._require_business(user)
        self._recipients.ensure_ready(user)
        profile = self._profile(user.id)
        if profile is None or profile.business_name is None:
            raise BusinessNotSet()
        return self._code_body(
            KIND_BUSINESS,
            seal_static(KIND_BUSINESS, user.id, profile.business_epoch),
            user,
            profile,
        )

    async def reset_business_code(self, user: User) -> dict:
        self._require_business(user)
        self._recipients.ensure_ready(user)
        profile = self._profile(user.id)
        if profile is None or profile.business_name is None:
            raise BusinessNotSet()
        await self._bump("reset:business", user.id, MAX_RESETS_PER_DAY, QrResetLimit())
        if profile.business_epoch >= MAX_EPOCH:
            raise QrResetLimit()
        profile.business_epoch += 1
        self._db.commit()
        log.info("qr reset kind=business user=%s", user.id)
        return self.business_code(user)

    # merchant (a verified business's own account, business plan 4.6) -----

    def _owned_payee(self, user: User) -> Payee:
        """The caller's business that may take merchant payments now, or
        raise. One business per person (B3)."""
        if not business_settings.business_qr_enabled(self._db):
            raise QrBusinessUnavailable()
        self._recipients.ensure_ready(user)
        business_id = (
            self._db.query(Business.id)
            .filter(Business.owner_user_id == user.id, Business.status.in_(RECEIVING))
            .scalar()
        )
        payee = payable_business(self._db, business_id) if business_id else None
        if payee is None:
            raise MerchantNotAvailable()
        return payee

    def _merchant_body(self, payee: Payee) -> dict:
        b = self._db.get(Business, payee.business_id)
        code = seal_static(KIND_MERCHANT, payee.business_id, int(b.merchant_epoch))
        return {
            "kind": KIND_MERCHANT,
            "code": code,
            "qr_text": qr_text(code),
            "business_id": str(payee.business_id),
            "business_name": payee.name,
            "verified_business": True,
        }

    def merchant_code(self, user: User) -> dict:
        return self._merchant_body(self._owned_payee(user))

    async def reset_merchant_code(self, user: User) -> dict:
        """Kill the old merchant code (old stickers resolve inactive)."""
        payee = self._owned_payee(user)
        await self._bump("reset:merchant", user.id, MAX_RESETS_PER_DAY, QrResetLimit())
        b = (
            self._db.query(Business)
            .filter(Business.id == payee.business_id)
            .with_for_update()
            .populate_existing()
            .one()
        )
        if b.merchant_epoch >= MAX_EPOCH:
            self._db.rollback()
            raise QrResetLimit()
        b.merchant_epoch += 1
        self._db.commit()
        log.info("qr reset kind=merchant user=%s", user.id)
        return self._merchant_body(payee)

    # request QRs --------------------------------------------------------

    def _request_body(self, req: QrPaymentRequest, user: User) -> dict:
        profile = self._profile(user.id) if req.business else None
        merchant = self._db.get(Business, req.business_id) if req.business_id else None
        payer_name = None
        if req.status == QrRequestStatus.paid and req.payer_id is not None:
            payer = self._db.get(User, req.payer_id)
            payer_name = display_name(payer) if payer is not None else None
        code = seal_request(req.id)
        return {
            "id": str(req.id),
            "kind": KIND_REQUEST,
            "code": code,
            "qr_text": qr_text(code),
            "name": display_name(user),
            "business_name": (
                merchant.legal_name
                if merchant is not None
                else profile.business_name
                if profile
                else None
            ),
            "merchant": merchant is not None,
            "amount": Decimal(req.amount).quantize(Decimal("0.01")),
            "status": req.status,
            "expires_at": _iso(req.expires_at),
            "paid_at": _iso(req.paid_at),
            "payer_name": payer_name,
        }

    def create_request(
        self, user: User, amount: Decimal, *, business: bool = False, merchant: bool = False
    ) -> dict:
        """``merchant``: paid into the caller's verified business account
        (business plan 4.6), same single use rules; it wins over ``business``."""
        self._recipients.ensure_ready(user)
        business_id = None
        if merchant:
            business_id = self._owned_payee(user).business_id
            business = False
        elif business:
            self._require_business(user)
            profile = self._profile(user.id)
            if profile is None or profile.business_name is None:
                raise BusinessNotSet()
        amount = Decimal(amount).quantize(Decimal("0.01"))
        if amount < MIN_TRANSFER:
            raise AmountTooLow()
        if amount > MAX_SCAN_AMOUNT:
            raise ScanAmountTooHigh()
        now = self._now()
        open_count = (
            self._db.query(func.count(QrPaymentRequest.id))
            .filter(
                QrPaymentRequest.requester_id == user.id,
                QrPaymentRequest.status.in_((QrRequestStatus.pending, QrRequestStatus.paying)),
                QrPaymentRequest.expires_at > now,
            )
            .scalar()
        )
        if open_count >= MAX_OPEN_REQUESTS:
            raise QrRequestLimit("open")
        today = (
            self._db.query(func.count(QrPaymentRequest.id))
            .filter(
                QrPaymentRequest.requester_id == user.id,
                QrPaymentRequest.created_at > now - timedelta(days=1),
            )
            .scalar()
        )
        if today >= MAX_REQUESTS_PER_DAY:
            raise QrRequestLimit("daily")
        seal_request(user.id)  # fail closed (503) before writing when there is no key
        req = QrPaymentRequest(
            requester_id=user.id,
            business=business,
            business_id=business_id,
            amount=amount,
            status=QrRequestStatus.pending,
            expires_at=(now + timedelta(seconds=REQUEST_TTL_SECONDS)).replace(microsecond=0),
            created_at=now,
            updated_at=now,
        )
        self._db.add(req)
        self._db.commit()
        log.info("qr request created user=%s", user.id)
        return self._request_body(req, user)

    def _own_request(self, user: User, request_id: str) -> QrPaymentRequest:
        try:
            rid = UUID(request_id)
        except (TypeError, ValueError):
            raise QrRequestNotFound() from None
        req = self.ledger.get(rid)
        if req is None or req.requester_id != user.id:
            raise QrRequestNotFound()
        return req

    def get_request(self, user: User, request_id: str) -> dict:
        req = self._own_request(user, request_id)
        self.ledger.settle(req)
        return self._request_body(req, user)

    def cancel_request(self, user: User, request_id: str) -> dict:
        req = self._own_request(user, request_id)
        self.ledger.settle(req)
        if req.status == QrRequestStatus.cancelled:
            return self._request_body(req, user)
        won = self._db.execute(
            update(QrPaymentRequest)
            .execution_options(synchronize_session=False)
            .where(
                QrPaymentRequest.id == req.id,
                QrPaymentRequest.status == QrRequestStatus.pending,
            )
            .values(status=QrRequestStatus.cancelled, resolved_at=self._now())
        ).rowcount
        self._db.commit()
        if won != 1:
            raise QrRequestNotOpen()
        req = self.ledger.get(req.id)
        assert req is not None
        return self._request_body(req, user)

    # resolve ------------------------------------------------------------

    def _payee_for(self, scanned, payer: User) -> tuple[UUID, dict]:
        """(payee id, extra ref claims and response fields) or raise."""
        if scanned.kind == KIND_REQUEST:
            req = self.ledger.get(scanned.subject_id)
            if req is None:
                raise ScanCodeInvalid()
            if req.requester_id == payer.id:
                raise SelfTransfer()
            self.ledger.settle(req)
            if req.status != QrRequestStatus.pending:
                self.ledger.refuse_if_closed(req, payer.id)
            if req.business_id is not None:
                merchant = payable_business(self._db, req.business_id)
                if merchant is None:
                    raise QrCodeInactive()
                return req.business_id, {
                    "claims": {"src": SOURCE_REQUEST, "qrr": str(req.id), BIZ_CLAIM: "1"},
                    "business_name": merchant.name,
                    "amount": Decimal(req.amount).quantize(Decimal("0.01")),
                    "code_expires_at": _iso(req.expires_at),
                    "request_id": str(req.id),
                    "merchant": merchant,
                }
            profile = self._profile(req.requester_id) if req.business else None
            business_name = profile.business_name if profile and self.business_enabled() else None
            return req.requester_id, {
                "claims": {"src": SOURCE_REQUEST, "qrr": str(req.id)},
                "business_name": business_name,
                "amount": Decimal(req.amount).quantize(Decimal("0.01")),
                "code_expires_at": _iso(req.expires_at),
                "request_id": str(req.id),
            }
        if scanned.kind == KIND_MERCHANT:
            merchant = payable_business(self._db, scanned.subject_id)
            b = self._db.get(Business, scanned.subject_id) if merchant else None
            if merchant is None or b is None or scanned.epoch != b.merchant_epoch:
                raise QrCodeInactive()
            # The owner may pay their own business (flagged when they pay).
            return scanned.subject_id, {
                "claims": {"src": SOURCE_MERCHANT, BIZ_CLAIM: "1"},
                "business_name": merchant.name,
                "amount": None,
                "code_expires_at": None,
                "request_id": None,
                "merchant": merchant,
            }
        user_id = scanned.subject_id
        if user_id == payer.id:
            raise SelfTransfer()
        profile = self._profile(user_id)
        if scanned.kind == KIND_PERSONAL:
            if scanned.epoch != (profile.personal_epoch if profile else 0):
                raise QrCodeInactive()
            business_name = None
        else:
            if (
                profile is None
                or profile.business_name is None
                or scanned.epoch != profile.business_epoch
                or not self.business_enabled()
            ):
                raise QrCodeInactive()
            business_name = profile.business_name
        return user_id, {
            "claims": {"src": _SOURCES[scanned.kind]},
            "business_name": business_name,
            "amount": None,
            "code_expires_at": None,
            "request_id": None,
        }

    async def resolve(self, payer: User, text: str) -> dict:
        """A scanned code to a ``recipient_ref`` bound to the payer. Spends
        the lookup budget; no outcome adds a lookup miss (S6). Fails closed
        when Redis is down."""
        rec = self._recipients
        try:
            await rec.check_throttles(payer.id)
        except RedisError as exc:
            log.error("scan resolve throttle unavailable err=%s", type(exc).__name__)
            raise PaymentsUnavailable("scan resolve throttle unavailable") from None
        try:
            scanned = open_code(text)
            payee_id, extra = self._payee_for(scanned, payer)
            # A merchant payee is a business, never looked up as a person.
            payee = None if extra.get("merchant") else rec.resolve_by_id(payee_id, payer.id)
        except (
            ScanCodeInvalid,
            QrCodeInactive,
            QrRequestPaid,
            QrRequestCancelled,
            ScanCodeExpired,
            SelfTransfer,
            PurchaseInFlight,
            RecipientNotFound,
        ) as exc:
            log.info("scan resolve outcome=%s payer=%s", type(exc).__name__, payer.id)
            raise
        log.info("scan resolve outcome=hit kind=%s payer=%s", scanned.kind, payer.id)
        if payee is None:
            # B15: the registered name and the verified mark only; no person's
            # name at all (``name`` is absent, not null).
            return {
                "recipient_ref": rec.issue_ref(payer.id, payee_id, extra=extra["claims"]),
                "business_name": extra["business_name"],
                "verified_business": True,
                "kind": scanned.kind,
                "amount": extra["amount"],
                "code_expires_at": extra["code_expires_at"],
                "request_id": extra["request_id"],
                "expires_in": REF_TTL_SECONDS,
            }
        return {
            "recipient_ref": rec.issue_ref(payer.id, payee.id, extra=extra["claims"]),
            "name": display_name(payee),
            "business_name": extra["business_name"],
            "kind": scanned.kind,
            "amount": extra["amount"],
            "code_expires_at": extra["code_expires_at"],
            "request_id": extra["request_id"],
            "expires_in": REF_TTL_SECONDS,
        }
