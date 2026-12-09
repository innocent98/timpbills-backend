"""Move a Paystack-era wallet balance to Anchor (phase 7, L6 to L8, L10).

One user, one commit. Under the per-user money lock and a wallet row lock the
service flips ``wallets.provider`` to ``anchor`` and, when the wallet holds
money, stages ONE book transfer Master -> user (``purpose=migration``) in the
phase 4 outbox, spend-locks the wallet with reason ``migrating``, and records
an ``anchor_wallet_migrations`` row. The mirror (``wallets.balance``) is never
changed by a migration: it already holds the money; Anchor catches up.
Completion (``AnchorMoneyService._finish_migration``) lifts the lock.

Everything is idempotent: the unique ``user_id`` on the migration row means a
rerun (batch script, auto-migrate on activation, a retried task) is a no-op.
Amounts are integer kobo through ``_kobo``; no PII is logged.
"""

from __future__ import annotations

import enum
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import (
    BookPurpose,
    BookStatus,
    MigrationStatus,
    NipStatus,
    SpendLockReason,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.anchor_nip_transfer import AnchorNipTransfer
from app.db.models.anchor_wallet_migration import AnchorWalletMigration
from app.db.models.payment import Payment
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services.anchor_money_service import (
    AnchorMoneyService,
    _kobo,
    _LockBusy,
    _LockUnavailable,
)
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService

# Paystack-era work that still needs the wallet on the Paystack rail. A user
# with any of these open is skipped and picked up by a later batch.
_PAYSTACK_FLIGHT_TYPES = (
    TransactionType.airtime,
    TransactionType.data,
    TransactionType.electricity,
    TransactionType.cable,
    TransactionType.flight,
    TransactionType.education,
    TransactionType.international_airtime,
    TransactionType.gift_card,
    TransactionType.betting_funding,
    TransactionType.epin,
    TransactionType.wallet_funding,
)
_FLIGHT_STATUSES = (TransactionStatus.pending, TransactionStatus.processing)
_CARD_FUNDING_STALE_AFTER = timedelta(hours=24)
_OPEN_BOOK_STATUSES = (BookStatus.queued, BookStatus.sending, BookStatus.failed)
_OPEN_NIP_STATUSES = (NipStatus.sending, NipStatus.pending)
# Consecutive failed balance checks (mismatch / negative delta) before a user
# is parked as needs_ops. Equals the migrate task's bounded retries, so the task
# and the batch script share one counter (the migration row's ``attempts``).
MAX_FAILED_ATTEMPTS = 12


class MigrationOutcome(str, enum.Enum):
    staged = "staged"  # balance above zero: credit staged, wallet locked
    completed_zero = "completed_zero"  # nothing to move: provider flipped
    already_migrated = "already_migrated"  # a migration row exists
    not_active = "not_active"  # Anchor account missing or not active
    not_paystack = "not_paystack"  # wallet is not on the Paystack rail
    in_flight = "in_flight"  # Paystack work still open: try later
    busy = "busy"  # the money lock is held: try later
    lock_unavailable = "lock_unavailable"  # Redis down: nothing done
    anchor_rows_open = "anchor_rows_open"  # an unsettled Anchor outbox or NIP row
    anchor_unavailable = "anchor_unavailable"  # the Anchor balance fetch failed
    negative_delta = "negative_delta"  # inbound credits exceed the mirror: not moved
    balance_mismatch = "balance_mismatch"  # Anchor holds less than applied inbound
    negative_mirror = "negative_mirror"  # mirror below zero: not moved
    needs_ops = "needs_ops"  # failed checks hit the cap: ops must reset the row


# Outcomes that mean "nothing was done, a later pass may succeed".
RETRYABLE = frozenset(
    {
        MigrationOutcome.in_flight,
        MigrationOutcome.busy,
        MigrationOutcome.lock_unavailable,
        MigrationOutcome.anchor_rows_open,
        MigrationOutcome.anchor_unavailable,
        MigrationOutcome.balance_mismatch,
    }
)


def notify_account_moved(db: Session, user_id: UUID) -> bool:
    """Send the ``anchor_account_moved`` notice (L14), at most once per user.

    The claim is ``notified_at``: one conditional UPDATE (null to now) that
    commits BEFORE the enqueue, so two racing callers, a rerun and the
    ``moved_backfill`` script can never both send. If the enqueue itself fails
    the claim is released so the backfill can pick the user up. Returns True
    when this call sent it. The account number goes to the owner's push and
    email only; nothing here logs it."""
    mig = db.query(AnchorWalletMigration).filter(AnchorWalletMigration.user_id == user_id).first()
    if mig is None or mig.status != MigrationStatus.completed or mig.notified_at is not None:
        return False
    acct = db.query(AnchorAccount).filter(AnchorAccount.user_id == user_id).first()
    user = db.get(User, user_id)
    if acct is None or not acct.account_number or user is None:
        return False
    bank_name = (acct.bank_name or "Providus Bank").title()
    account_number = acct.account_number
    email = user.email
    claimed = db.execute(
        update(AnchorWalletMigration)
        .where(AnchorWalletMigration.id == mig.id, AnchorWalletMigration.notified_at.is_(None))
        .values(notified_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    ).rowcount
    db.commit()
    if claimed != 1:
        return False
    try:
        from app.services.notification_service import (  # noqa: PLC0415
            NotificationEvent,
            build_account_moved_context,
        )
        from app.workers.tasks.notification_tasks import dispatch_delay  # noqa: PLC0415

        dispatch_delay(
            user_id=str(user_id),
            user_email=email,
            event=NotificationEvent.anchor_account_moved,
            context=build_account_moved_context(
                bank_name=bank_name, account_number=account_number
            ),
        )
    except Exception as exc:  # noqa: BLE001 - release the claim so the backfill retries
        log.warning("anchor_migration: moved notice enqueue failed err=%s", type(exc).__name__)
        db.rollback()
        db.execute(
            update(AnchorWalletMigration)
            .where(AnchorWalletMigration.id == mig.id)
            .values(notified_at=None)
            .execution_options(synchronize_session=False)
        )
        db.commit()
        return False
    return True


def has_paystack_work_in_flight(db: Session, user_id: UUID, *, now: datetime | None = None) -> bool:
    """Open Paystack-rail work. An abandoned card checkout stays ``pending``
    forever, so card funding older than 24 h no longer blocks; a dedicated
    account (DVA) credit always does."""
    stale_before = (now or datetime.now(UTC)) - _CARD_FUNDING_STALE_AFTER
    rows = (
        db.query(Transaction.type, Transaction.meta, Transaction.created_at)
        .filter(
            Transaction.user_id == user_id,
            Transaction.type.in_(_PAYSTACK_FLIGHT_TYPES),
            Transaction.status.in_(_FLIGHT_STATUSES),
        )
        .all()
    )
    for tx_type, meta, created_at in rows:
        if tx_type != TransactionType.wallet_funding:
            return True
        channel = (meta or {}).get("funding_channel")
        if channel == "dedicated_nuban":
            return True
        created = created_at if created_at.tzinfo else created_at.replace(tzinfo=UTC)
        if created >= stale_before:
            return True
    return False


def applied_inbound_kobo(db: Session, user_id: UUID) -> int:
    """Sum of money Anchor holds that the mirror already counts: every
    successful funding transaction linked to an Anchor payment row, whatever
    the reference prefix. That covers NIP and bank-transfer inbound
    (``anchor:`` / ``anchor_py:``) and external Master credits (``anchor_bk:``,
    L12), which credit a Paystack-rail wallet's mirror too. Excluded: a
    forwarded DVA credit (``forwarded_to_anchor``) and migration rows (their
    own type), which are never a pre-existing Anchor hold."""
    rows = (
        db.query(Transaction.amount, Transaction.meta)
        .join(Payment, Payment.transaction_id == Transaction.id)
        .filter(
            Transaction.user_id == user_id,
            Transaction.type == TransactionType.wallet_funding,
            Transaction.status == TransactionStatus.success,
            Payment.provider == "anchor",
        )
        .all()
    )
    total = sum(
        (
            Decimal(amount)
            for amount, meta in rows
            if not (meta or {}).get("forwarded_to_anchor")
        ),
        Decimal(0),
    )
    return _kobo(total)


def anchor_levy_kobo(db: Session, user_id: UUID) -> int:
    """Anchor-side deductions phase 6 already models: a ``levy`` row is a mirror
    debit that mirrors what Anchor itself took (stamp duty), with no Master
    movement. The reconciler never writes one."""
    total = (
        db.query(func.coalesce(func.sum(Transaction.amount), 0))
        .filter(
            Transaction.user_id == user_id,
            Transaction.type == TransactionType.levy,
            Transaction.status == TransactionStatus.success,
        )
        .scalar()
    )
    return _kobo(Decimal(total))


def expected_anchor_kobo(db: Session, user_id: UUID) -> int:
    """What the deposit account must hold before the move: applied inbound money
    minus the deductions Anchor took and the mirror recorded."""
    return applied_inbound_kobo(db, user_id) - anchor_levy_kobo(db, user_id)


def migration_delta_kobo(mirror_kobo: int, expected_anchor_kobo: int) -> int:
    """What Master must send: the mirror minus what Anchor already holds."""
    return mirror_kobo - expected_anchor_kobo


def has_open_anchor_rows(db: Session, user_id: UUID) -> bool:
    """Any unsettled Anchor outbox book row or NIP transfer for the user: the
    mirror and Anchor legitimately differ until it settles."""
    book = (
        db.query(AnchorBookTransfer.id)
        .filter(
            or_(
                AnchorBookTransfer.user_id == user_id,
                AnchorBookTransfer.counterparty_user_id == user_id,
            ),
            AnchorBookTransfer.status.in_(_OPEN_BOOK_STATUSES),
        )
        .first()
    )
    if book is not None:
        return True
    return (
        db.query(AnchorNipTransfer.id)
        .filter(
            AnchorNipTransfer.user_id == user_id,
            AnchorNipTransfer.status.in_(_OPEN_NIP_STATUSES),
        )
        .first()
        is not None
    )


class WalletMigrationService:
    def __init__(
        self,
        db: Session,
        client: Any,
        redis: Any,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = db
        self._client = client
        self._now = now or (lambda: datetime.now(UTC))
        self._money = AnchorMoneyService(db, client, redis, now=self._now)
        self._wallet = WalletService(db=db)
        self._tx = TransactionService(db=db)

    async def migrate(self, user_id: UUID) -> MigrationOutcome:
        try:
            async with self._money.money_lock(user_id):
                return await self._migrate_locked(user_id)
        except _LockBusy:
            return MigrationOutcome.busy
        except _LockUnavailable:
            return MigrationOutcome.lock_unavailable

    async def _migrate_locked(self, user_id: UUID) -> MigrationOutcome:
        # A start-of-call read must not be served from a stale identity map.
        self._db.rollback()
        existing = (
            self._db.query(AnchorWalletMigration.status)
            .filter(AnchorWalletMigration.user_id == user_id)
            .first()
        )
        if existing is not None:
            if existing[0] == MigrationStatus.needs_ops:
                return MigrationOutcome.needs_ops
            if existing[0] != MigrationStatus.retrying:
                return MigrationOutcome.already_migrated
        acct = (
            self._db.query(AnchorAccount.status, AnchorAccount.deposit_account_id)
            .filter(AnchorAccount.user_id == user_id)
            .first()
        )
        if acct is None or acct[0] != AnchorAccountStatus.active or not acct[1]:
            return MigrationOutcome.not_active
        deposit_id = acct[1]

        # Wallets are created lazily: an unborn wallet is a zero wallet.
        self._wallet.ensure_wallet(user_id)
        self._db.commit()  # the Anchor fetch below runs with no open transaction
        early = self._skip_reason(user_id, self._read_wallet(user_id))
        if early is not None:
            self._db.rollback()
            return self._counted(user_id, early)
        mirror_before = _kobo(self._read_wallet(user_id).balance)

        # The deposit account may already hold money: inbound transfers credit
        # Anchor and (once applied) the mirror for every active account, whatever
        # the wallet provider. Master sends mirror minus the inbound credits
        # already applied to the mirror; an inbound Anchor holds but the mirror
        # has not got yet is applied later and lands on top, so the end state is
        # exact whatever the timing. The Anchor balance is only a sanity floor,
        # fetched without a wallet row lock held across the network call.
        self._db.rollback()
        try:
            balance = await self._client.get_balance(deposit_id)
        except Exception as exc:  # noqa: BLE001 - logged by type; a later pass retries
            log.warning("anchor_migration: balance fetch failed err=%s", type(exc).__name__)
            return MigrationOutcome.anchor_unavailable
        anchor_kobo = int(balance.available_kobo)

        await self._before_wallet_lock()
        wallet = self._db.execute(
            select(Wallet)
            .where(Wallet.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()
        skip = self._skip_reason(user_id, wallet)
        if skip is not None:
            self._db.rollback()
            return self._counted(user_id, skip)
        mirror_kobo = _kobo(wallet.balance)
        if mirror_kobo != mirror_before:
            # The mirror moved while the Anchor balance was in flight: the
            # delta would be stale. Nothing done; a later pass recomputes.
            self._db.rollback()
            return MigrationOutcome.busy
        if mirror_kobo < 0:
            self._db.rollback()
            log.error("anchor_migration_negative_mirror user_id=%s", user_id)
            return MigrationOutcome.negative_mirror
        expected_kobo = expected_anchor_kobo(self._db, user_id)
        if anchor_kobo != expected_kobo:
            # The deposit account must hold exactly the applied inbound money
            # less the deductions already modelled. Anything else (money moved
            # out, or money in we have not applied or explained) is not ours to
            # guess: retry, then park for ops.
            self._db.rollback()
            log.error(
                "anchor_migration_balance_mismatch user_id=%s anchor_kobo=%s expected_kobo=%s",
                user_id,
                anchor_kobo,
                expected_kobo,
            )
            return self._failed_attempt(user_id, MigrationOutcome.balance_mismatch)
        kobo = migration_delta_kobo(mirror_kobo, expected_kobo)
        if kobo < 0:
            self._db.rollback()
            log.error(
                "anchor_migration_negative_delta user_id=%s mirror_kobo=%s expected_kobo=%s",
                user_id,
                mirror_kobo,
                expected_kobo,
            )
            return self._failed_attempt(user_id, MigrationOutcome.negative_delta)
        amount = Decimal(kobo) / 100
        now = self._now()
        try:
            if kobo == 0:
                wallet.provider = WalletProvider.anchor
                self._write_row(
                    user_id,
                    amount_kobo=0,
                    status=MigrationStatus.completed,
                    now=now,
                    completed_at=now,
                )
                self._db.commit()
            else:
                wallet.provider = WalletProvider.anchor
                wallet.spend_locked = True
                wallet.spend_locked_reason = SpendLockReason.migrating
                tx = self._tx.create(
                    user_id=user_id,
                    type=TransactionType.migration,
                    amount=amount,
                    meta={"purpose": "migration"},
                    reference_prefix="TMPM",
                    commit=False,
                )
                self._tx.transition(
                    tx,
                    to_status=TransactionStatus.processing,
                    reason="anchor_migration_staged",
                    commit=False,
                )
                book = self._money.stage_credit(
                    user_id=user_id, tx=tx, purpose=BookPurpose.migration, amount=amount
                )
                self._write_row(
                    user_id,
                    amount_kobo=kobo,
                    book_transfer_id=book.id,
                    status=MigrationStatus.staged,
                    now=now,
                )
                self._db.commit()  # the after_commit hook enqueues the send
        except IntegrityError:
            # Another writer (a run without the Redis lock) got there first.
            self._db.rollback()
            return MigrationOutcome.already_migrated
        if kobo == 0:
            self._notify_zero(user_id)
            return MigrationOutcome.completed_zero
        log.info("anchor_migration_staged kobo=%s", kobo)
        return MigrationOutcome.staged

    async def _before_wallet_lock(self) -> None:
        """No-op seam, called after the provider/mirror reads and right before
        the wallet row lock. Concurrency tests replace it to release a racing
        writer into exactly this window."""

    def _write_row(self, user_id: UUID, *, now: datetime, **fields: Any) -> None:
        """Insert the user's migration row, or finish the ``retrying`` one in
        place (the unique user_id allows one row, whose attempts are kept)."""
        row = self._db.execute(
            select(AnchorWalletMigration)
            .where(AnchorWalletMigration.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if row is None:
            self._db.add(AnchorWalletMigration(user_id=user_id, created_at=now, **fields))
            return
        for key, value in fields.items():
            setattr(row, key, value)

    def _counted(self, user_id: UUID, outcome: MigrationOutcome) -> MigrationOutcome:
        """Skips ops must be able to see: Paystack work still open blocks the
        move, and a gift card stuck in review would otherwise be invisible after
        the task's retries run out. Count it on the (retrying) migration row;
        nothing is staged. Other skips (busy, rows open, not paystack) stay quiet."""
        if outcome is MigrationOutcome.in_flight:
            return self._failed_attempt(user_id, outcome)
        return outcome

    def _failed_attempt(self, user_id: UUID, outcome: MigrationOutcome) -> MigrationOutcome:
        """Count a failed check (balance mismatch, negative delta, or Paystack
        work still open) on the user's migration row (one commit,
        nothing staged, wallet untouched). At the cap the row becomes
        ``needs_ops`` and stays that way until ops reset it."""
        try:
            row = self._db.execute(
                select(AnchorWalletMigration)
                .where(AnchorWalletMigration.user_id == user_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
            if row is None:
                row = AnchorWalletMigration(
                    user_id=user_id,
                    amount_kobo=0,
                    status=MigrationStatus.retrying,
                    attempts=0,
                    created_at=self._now(),
                )
                self._db.add(row)
            row.attempts = int(row.attempts or 0) + 1
            if row.attempts >= MAX_FAILED_ATTEMPTS:
                row.status = MigrationStatus.needs_ops
                self._db.commit()
                log.error(
                    "anchor_migration_needs_ops user_id=%s attempts=%s last=%s",
                    user_id,
                    row.attempts,
                    outcome.value,
                )
                return MigrationOutcome.needs_ops
            self._db.commit()
        except IntegrityError:
            self._db.rollback()
        return outcome

    def _read_wallet(self, user_id: UUID) -> Wallet:
        return self._db.execute(
            select(Wallet)
            .where(Wallet.user_id == user_id)
            .execution_options(populate_existing=True)
        ).scalar_one()

    def _skip_reason(self, user_id: UUID, wallet: Wallet) -> MigrationOutcome | None:
        if wallet.provider != WalletProvider.paystack:
            return MigrationOutcome.not_paystack
        if has_paystack_work_in_flight(self._db, user_id, now=self._now()):
            return MigrationOutcome.in_flight
        if has_open_anchor_rows(self._db, user_id):
            return MigrationOutcome.anchor_rows_open
        return None

    def _notify_zero(self, user_id: UUID) -> None:
        try:
            notify_account_moved(self._db, user_id)
        except Exception as exc:  # noqa: BLE001 - a notice never undoes a migration
            log.warning("anchor_migration: notify failed err=%s", type(exc).__name__)
