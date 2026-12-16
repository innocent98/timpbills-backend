"""Compare the wallet mirror to Anchor's balance and keep a drift list.

Money safety: this service NEVER writes ``wallets.balance`` and never moves
money. The only thing it can credit is one specific, Anchor-confirmed inbound
transfer, and only through ``AnchorInboundService.apply`` (the same path the
webhook uses). Any other mismatch is recorded as a drift row for a human.
"""

from __future__ import annotations

import enum
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import BookStatus, MigrationStatus, NipStatus, WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_balance_drift import AnchorBalanceDrift, DriftStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.anchor_nip_transfer import AnchorNipTransfer
from app.db.models.anchor_wallet_migration import AnchorWalletMigration
from app.db.models.payment import Payment
from app.db.models.wallet import Wallet
from app.integrations.anchor.errors import AnchorError
from app.services.anchor_bank_transfer_service import NIP_STUCK_AFTER
from app.services.anchor_inbound_service import (
    AnchorInboundService,
    InboundOutcome,
    InboundRaceLost,
    InboundResult,
    dispatch_money_received,
)
from app.services.app_setting_service import AppSettingService

# A queued movement younger than this is still the purchase's own to send.
# A fresh inbound is the webhook's to credit; the backstop waits this long.
BACKSTOP_MIN_AGE = timedelta(minutes=5)
_LIVE = (DriftStatus.suspect, DriftStatus.open)
_MASTER_ALERT_KEY = "anchor_master_float_alert_naira"
_MASTER_ALERT_DEFAULT = Decimal("50000")


class ReconcileOutcome(str, enum.Enum):
    matched = "matched"
    credited_then_matched = "credited_then_matched"
    drift_suspect = "drift_suspect"
    drift_open = "drift_open"
    skipped = "skipped"
    skipped_in_flight = "skipped_in_flight"
    backstop_only = "backstop_only"


def _parse_created_at(raw: str | None) -> datetime | None:
    """Anchor sends ISO strings, usually without a timezone (UTC)."""
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _kobo(balance: Decimal) -> int:
    return int((Decimal(balance) * 100).to_integral_value())


class AnchorReconcileService:
    def __init__(self, db: Session, client, *, now: Callable[[], datetime]) -> None:
        self._db = db
        self._client = client
        self._now = now

    def _has_in_flight_movement(self, user_id: UUID) -> bool:
        """An outbox row in ``sending``. A queued row never has an Anchor
        movement in flight (``_claim`` sets ``sending`` before any send, and a
        reschedule sets ``queued`` only after FAILED). Also a NIP transfer in
        ``sending`` or ``pending`` (L19): the mirror sits below Anchor's
        available by fee timing and the duty reservation. A pending row older
        than the stuck alert (1 hour) stops being skipped so a stuck one shows
        as drift."""
        nip = (
            self._db.query(AnchorNipTransfer.id)
            .filter(
                AnchorNipTransfer.user_id == user_id,
                AnchorNipTransfer.created_at >= self._now() - NIP_STUCK_AFTER,
                or_(
                    # unknown create: Anchor may or may not hold the money
                    and_(
                        AnchorNipTransfer.status == NipStatus.sending,
                        AnchorNipTransfer.anchor_transfer_id.is_(None),
                    ),
                    AnchorNipTransfer.status == NipStatus.pending,
                ),
            )
            .first()
        )
        if nip is not None:
            return True
        if (
            self._db.query(AnchorWalletMigration.id)
            .filter(
                AnchorWalletMigration.user_id == user_id,
                AnchorWalletMigration.status == MigrationStatus.staged,
            )
            .first()
            is not None
        ):
            # Phase 7 L19: the mirror holds the balance while Anchor catches up
            # through the migration credit, in every row state (a retrying
            # credit sits in ``queued``, which the check below ignores).
            return True
        row = (
            self._db.query(AnchorBookTransfer.id)
            .filter(
                or_(
                    AnchorBookTransfer.user_id == user_id,
                    AnchorBookTransfer.counterparty_user_id == user_id,
                ),
                AnchorBookTransfer.status == BookStatus.sending,
            )
            .first()
        )
        return row is not None

    def _wallet(self, user_id: UUID) -> Wallet | None:
        return self._db.query(Wallet).filter(Wallet.user_id == user_id).first()

    async def reconcile_account(self, anchor_account_id: UUID) -> ReconcileOutcome:
        acct = self._db.get(AnchorAccount, anchor_account_id)
        if (
            acct is None
            or acct.status is not AnchorAccountStatus.active
            or not acct.deposit_account_id
        ):
            return ReconcileOutcome.skipped
        user_id, deposit_id = acct.user_id, acct.deposit_account_id

        # The inbound backstop runs for EVERY active account, whatever the
        # wallet provider and whatever the balance gap: a missed COMPLETED
        # inbound must never depend on the mirror being below Anchor.
        try:
            credited = await self._backstop(user_id, deposit_id)
        except InboundRaceLost:
            # apply() rolled the whole session back: nothing staged is
            # usable. Next pass retries from scratch.
            self._db.rollback()
            log.info("anchor_reconcile: race lost, skipping account user_id=%s", user_id)
            return ReconcileOutcome.skipped
        self._db.expire_all()
        acct = self._db.get(AnchorAccount, anchor_account_id)
        wallet = self._wallet(user_id)
        if acct is None:
            return ReconcileOutcome.skipped
        if wallet is None or wallet.provider is not WalletProvider.anchor:
            # Balance comparison and drift rows are for anchor wallets only: a
            # paystack-provider wallet legitimately differs from Anchor.
            acct.reconciled_at = self._now()
            self._db.commit()
            return ReconcileOutcome.backstop_only

        if self._has_in_flight_movement(user_id):
            # L13: the mirror and Anchor legitimately differ mid-movement.
            # Comparing now would raise a false overcredit alarm. Leave
            # reconciled_at alone so the next pass picks this account first.
            log.info("anchor_reconcile: skipped_in_flight user_id=%s", user_id)
            self._db.commit()
            return ReconcileOutcome.skipped_in_flight

        balance = await self._client.get_balance(deposit_id)
        mirror = _kobo(wallet.balance)

        if balance.available_kobo == mirror:
            self._clear_live_drift(user_id)
            acct.reconciled_at = self._now()
            self._db.commit()
            return ReconcileOutcome.credited_then_matched if credited else ReconcileOutcome.matched
        outcome = self._record_drift(acct, balance.available_kobo, mirror)
        acct.reconciled_at = self._now()
        self._db.commit()
        return outcome

    async def _backstop(self, user_id: UUID, deposit_id: str) -> bool:
        """Credit COMPLETED inbound transfers and settled bank-transfer payments
        the webhook never applied. Returns True when at least one was credited."""
        items = await self._client.list_inbound_transfers(deposit_id)
        cutoff = self._now() - BACKSTOP_MIN_AGE
        credited = False
        for item in items:
            if item.status != "COMPLETED":
                continue
            created = _parse_created_at(item.created_at)
            if created is None or created > cutoff:
                continue  # unparseable or too young: the webhook still owns it
            if (
                self._db.query(Payment.id)
                .filter(Payment.provider_reference == f"anchor:{item.id}")
                .first()
            ):
                continue
            result = await AnchorInboundService(self._db, self._client).apply(
                item.id, source="reconcile"
            )
            credited |= self._finish(result, item.id)

        # Bank transfers into the virtual NUBAN arrive as Payments, not as
        # inbound transfers. apply_payment re-fetches and requires every
        # settlement COMPLETED, so a young or unsettled payment is skipped here.
        for payment in await self._client.list_payments(deposit_id, size=20):
            created = _parse_created_at(payment.paid_at or payment.created_at)
            if created is None or created > cutoff:
                continue
            if (
                self._db.query(Payment.id)
                .filter(Payment.provider_reference == f"anchor_py:{payment.id}")
                .first()
            ):
                continue
            try:
                result = await AnchorInboundService(self._db, self._client).apply_payment(
                    payment.id, source="reconcile"
                )
            except AnchorError as exc:
                # One unreadable or failing payment must not stop the others
                # or the drift step; the next pass retries it.
                self._db.rollback()
                log.warning(
                    "anchor_reconcile: payment skipped id=%s status=%s", payment.id, exc.status
                )
                continue
            credited |= self._finish(result, payment.id)
        return credited

    def _finish(self, result: InboundResult, item_id: str) -> bool:
        """Commit and notify a credit; roll back anything else. True if credited."""
        if result.outcome is not InboundOutcome.credited:
            self._db.rollback()
            return False
        self._db.commit()
        log.info(
            "anchor_reconcile: credited missed inbound id=%s kobo=%s",
            item_id,
            int((result.amount or Decimal(0)) * 100),
        )
        dispatch_money_received(result)
        return True

    def _live_drift(self, user_id: UUID) -> AnchorBalanceDrift | None:
        return (
            self._db.query(AnchorBalanceDrift)
            .filter(AnchorBalanceDrift.user_id == user_id, AnchorBalanceDrift.status.in_(_LIVE))
            .first()
        )

    def _clear_live_drift(self, user_id: UUID) -> None:
        drift = self._live_drift(user_id)
        if drift is not None:
            drift.status = DriftStatus.cleared
            drift.last_seen_at = self._now()

    def _record_drift(self, acct: AnchorAccount, anchor_kobo: int, mirror: int) -> ReconcileOutcome:
        now = self._now()
        diff = anchor_kobo - mirror
        drift = self._live_drift(acct.user_id)
        if drift is None:
            if diff < 0:
                wallet = self._wallet(acct.user_id)
                log.error(
                    "anchor_drift_overcredit wallet_id=%s anchor_kobo=%s mirror_kobo=%s",
                    wallet.id if wallet else None,
                    anchor_kobo,
                    mirror,
                )
            self._db.add(
                AnchorBalanceDrift(
                    user_id=acct.user_id,
                    anchor_account_id=acct.id,
                    status=DriftStatus.suspect,
                    anchor_available_kobo=anchor_kobo,
                    mirror_kobo=mirror,
                    diff_kobo=diff,
                    first_seen_at=now,
                    last_seen_at=now,
                    passes=1,
                )
            )
            return ReconcileOutcome.drift_suspect
        previous_diff = drift.diff_kobo
        was_open = drift.status is DriftStatus.open
        drift.status = DriftStatus.open
        drift.anchor_available_kobo = anchor_kobo
        drift.mirror_kobo = mirror
        drift.diff_kobo = diff
        drift.last_seen_at = now
        drift.passes = (drift.passes or 0) + 1
        if not was_open or previous_diff != diff:
            log.error("anchor_drift_open user_id=%s diff_kobo=%s", acct.user_id, diff)
        return ReconcileOutcome.drift_open

    async def check_master_float(self) -> None:
        now = self._now()
        accounts = await self._client.list_org_accounts("MASTER")
        if not accounts:
            log.warning("anchor_master_float: no MASTER account found")
            return
        balance = await self._client.get_balance(accounts[0].id)
        available = Decimal(balance.available_kobo) / 100
        threshold = AppSettingService(db=self._db).get_decimal(
            _MASTER_ALERT_KEY, default=_MASTER_ALERT_DEFAULT
        )
        # The task runs every 5 minutes: alert only in the first 5 minutes of
        # each hour, so a low float is one line per hour, not twelve.
        if available < threshold and now.minute < 5:
            log.error("anchor_master_low available_naira=%s", available.quantize(Decimal(1)))
