"""Wallet holds: place and release (AML plan Task 6b, section 4.2).

A hold reserves part of a wallet's balance. It never moves money: available
balance (``WalletService.available_balance``) drops by the held amount and
every outbound pre-check reads available balance.

**Never overdraws** (``test_concurrent_spend_and_hold_never_overdraws``): the
placement takes the wallet row lock (``FOR UPDATE``) that the customer-started
debit also takes, so a spend and a hold serialise; the endpoint additionally
holds the per-user Anchor money lock so a hold is never placed while an Anchor
send is between its pre-check and its mirror debit. The placement also counts
outbound Anchor money not yet mirrored (book debits queued or sending, NIP
transfers sending), so a hold never reserves money that is already leaving.

Each write flushes and records the audit row in the same transaction; the
caller commits (Global Constraints: if the audit insert fails, nothing happened).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import BookDirection, BookPurpose, BookStatus, NipStatus
from app.db.models.admin_user import AdminUser
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.anchor_nip_transfer import AnchorNipTransfer
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.db.models.wallet_hold import WalletHold
from app.services.admin_audit_service import AdminAuditService
from app.services.user_access_service import ACCESS_REASON_CODES
from app.services.wallet_service import WalletService

# The access reason codes plus the recall case (Task 9 places holds for it).
HOLD_REASON_CODES = (*ACCESS_REASON_CODES, "transfer_recall")
NOTE_MAX = 1000
NOTIFY_OFF_REASON_MIN = 10
AMOUNT_MAX = Decimal("100000000.00")


@dataclass
class WalletHoldError(Exception):
    code: str
    status: int
    message: str
    details: dict = field(default_factory=dict)

    def __str__(self) -> str:
        return self.code


def _amount(raw: Any) -> Decimal:
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        value = Decimal("NaN")
    if (
        not value.is_finite() or value <= 0 or value > AMOUNT_MAX or value.as_tuple().exponent < -2  # type: ignore[operator]
    ):
        raise WalletHoldError(
            "HOLD_AMOUNT_INVALID",
            422,
            "Enter an amount above zero with at most two decimal places.",
        )
    return value.quantize(Decimal("0.01"))


def _note(note: str | None, *, required: bool) -> str | None:
    note = (note or "").strip() or None
    if note is not None and len(note) > NOTE_MAX:
        raise WalletHoldError(
            "HOLD_NOTE_TOO_LONG", 422, f"Keep the note under {NOTE_MAX} characters."
        )
    if required and (note is None or len(note) < 3):
        raise WalletHoldError(
            "HOLD_NOTE_REQUIRED", 422, "A note of at least 3 characters is required."
        )
    return note


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None or dt.tzinfo is not None:
        return dt
    return dt.replace(tzinfo=UTC)


def is_active(hold: WalletHold, now: datetime | None = None) -> bool:
    now = now or datetime.now(UTC)
    expires = _aware(hold.expires_at)
    return hold.released_at is None and (expires is None or expires > now)


def hold_dict(hold: WalletHold, now: datetime | None = None) -> dict:
    return {
        "id": str(hold.id),
        "kind": "wallet",
        "user_id": str(hold.user_id),
        "amount": str(Decimal(hold.amount).quantize(Decimal("0.01"))),
        "reason_code": hold.reason_code,
        "note": hold.note,
        "case_id": str(hold.case_id) if hold.case_id else None,
        "notify": bool(hold.notify),
        "status": "active"
        if is_active(hold, now)
        else ("released" if hold.released_at is not None else "expired"),
        "placed_by": str(hold.placed_by),
        "created_at": _aware(hold.created_at).isoformat() if hold.created_at else None,
        "expires_at": _aware(hold.expires_at).isoformat() if hold.expires_at else None,
        "released_at": _aware(hold.released_at).isoformat() if hold.released_at else None,
        "released_by": str(hold.released_by) if hold.released_by else None,
        "release_reason": hold.release_reason,
    }


def unmirrored_outbound(db: Session, user_id: UUID) -> Decimal:
    """Anchor money already leaving that the wallet mirror does not show yet.

    Book rows are owned by the payer: purchases (``debit``, user to Master)
    and P2P sends (``transfer``, user to user; the sender's mirror is debited
    only when the transfer completes). The recipient of a P2P is never
    counted here: their row ``user_id`` is the sender."""
    book = (
        db.query(func.coalesce(func.sum(AnchorBookTransfer.amount_kobo), 0))
        .filter(
            AnchorBookTransfer.user_id == user_id,
            AnchorBookTransfer.direction.in_((BookDirection.debit, BookDirection.transfer)),
            AnchorBookTransfer.status.in_((BookStatus.queued, BookStatus.sending)),
            AnchorBookTransfer.purpose != BookPurpose.migration,
        )
        .scalar()
    )
    nip = (
        db.query(
            func.coalesce(
                func.sum(
                    AnchorNipTransfer.amount_kobo
                    + AnchorNipTransfer.fee_kobo
                    # A collected duty has its own book debit already.
                    + case(
                        (
                            AnchorNipTransfer.levy_transaction_id.is_(None),
                            AnchorNipTransfer.levy_kobo,
                        ),
                        else_=0,
                    )
                ),
                0,
            )
        )
        .filter(AnchorNipTransfer.user_id == user_id, AnchorNipTransfer.status == NipStatus.sending)
        .scalar()
    )
    return (Decimal(int(book or 0)) + Decimal(int(nip or 0))) / 100


class WalletHoldService:
    @staticmethod
    def place(
        db: Session,
        *,
        actor: AdminUser,
        user_id: UUID,
        amount: Any,
        reason_code: str,
        note: str | None,
        notify: bool = True,
        notify_off_reason: str | None = None,
        expires_at: datetime | None = None,
        case_id: UUID | None = None,
        request: Any = None,
        now: datetime | None = None,
    ) -> WalletHold:
        now = now or datetime.now(UTC)
        value = _amount(amount)
        if reason_code not in HOLD_REASON_CODES:
            raise WalletHoldError(
                "HOLD_REASON_INVALID",
                422,
                "Pick a reason from the list.",
                {"allowed": list(HOLD_REASON_CODES)},
            )
        note = _note(note, required=(reason_code == "other"))
        if not notify:
            off = (notify_off_reason or "").strip()
            if len(off) < NOTIFY_OFF_REASON_MIN:
                raise WalletHoldError(
                    "NOTIFY_OFF_REASON_REQUIRED",
                    422,
                    f"Say why the customer is not told (at least {NOTIFY_OFF_REASON_MIN} characters).",
                )
            note = f"{note or ''}\n[customer not told: {off[:NOTE_MAX]}]".strip()
        expires_at = _aware(expires_at)
        if expires_at is not None and expires_at <= now:
            raise WalletHoldError("HOLD_EXPIRY_INVALID", 422, "The expiry must be in the future.")
        if db.query(User.id).filter(User.id == user_id).first() is None:
            raise WalletHoldError("USER_NOT_FOUND", 404, "User not found")

        wallets = WalletService(db=db)
        wallet = (
            db.query(Wallet)
            .filter(Wallet.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
            .first()
        )
        balance = Decimal(wallet.balance) if wallet is not None else Decimal("0.00")
        room = (
            balance
            - wallets.held_total(user_id=user_id, now=now)
            - unmirrored_outbound(db, user_id)
        )
        if value > room:
            raise WalletHoldError(
                "HOLD_EXCEEDS_BALANCE",
                409,
                "The hold is more than the money left to hold in this wallet.",
                {"holdable": str(max(room, Decimal("0.00")).quantize(Decimal("0.01")))},
            )
        hold = WalletHold(
            user_id=user_id,
            amount=value,
            reason_code=reason_code,
            note=note,
            case_id=case_id,
            notify=notify,
            placed_by=actor.id,
            created_at=now,
            expires_at=expires_at,
        )
        db.add(hold)
        db.flush()
        AdminAuditService.record(
            db,
            actor=actor,
            action="funds.hold",
            target_type="user",
            target_id=str(user_id),
            after={
                "hold_id": str(hold.id),
                "amount": str(value),
                "reason_code": reason_code,
                "notify": notify,
                "expires_at": expires_at.isoformat() if expires_at else None,
            },
            reason=f"{reason_code}: {note}" if note else reason_code,
            request=request,
        )
        return hold

    @staticmethod
    def release(
        db: Session,
        *,
        actor: AdminUser,
        hold_id: UUID,
        reason: str,
        request: Any = None,
        now: datetime | None = None,
    ) -> WalletHold:
        now = now or datetime.now(UTC)
        reason = (reason or "").strip()
        if len(reason) < 3 or len(reason) > NOTE_MAX:
            raise WalletHoldError(
                "HOLD_NOTE_REQUIRED", 422, "A reason of 3 to 1000 characters is required."
            )
        hold = (
            db.query(WalletHold)
            .filter(WalletHold.id == hold_id)
            .with_for_update()
            .execution_options(populate_existing=True)
            .first()
        )
        if hold is None:
            raise WalletHoldError("HOLD_NOT_FOUND", 404, "Hold not found")
        if not is_active(hold, now):
            raise WalletHoldError(
                "HOLD_NOT_ACTIVE",
                409,
                "This hold is no longer active.",
                {"status": hold_dict(hold, now)["status"]},
            )
        hold.released_at = now
        hold.released_by = actor.id
        hold.release_reason = reason
        db.flush()
        AdminAuditService.record(
            db,
            actor=actor,
            action="funds.release",
            target_type="user",
            target_id=str(hold.user_id),
            before={"hold_id": str(hold.id), "amount": str(hold.amount), "status": "active"},
            after={"hold_id": str(hold.id), "status": "released"},
            reason=reason,
            request=request,
        )
        return hold


def notify_user(db: Session, user_id: UUID, event_name: str) -> None:
    """Queue the neutral push and email (to a verified address) after commit.
    Never raises. Shared by the wallet and payment hold actions."""
    try:
        user = db.get(User, user_id)
        email = user.email if user is not None and user.email_verified else None
        from app.services.notification_service import (  # noqa: PLC0415
            NotificationEvent,
            _dispatch_safely,
        )

        _dispatch_safely(user_id, email, NotificationEvent(event_name), {})
    except Exception as exc:  # noqa: BLE001 - a notice never undoes the hold
        log.warning("funds notify failed event=%s err=%s", event_name, type(exc).__name__)
