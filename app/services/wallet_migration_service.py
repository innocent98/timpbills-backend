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
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import (
    BookPurpose,
    MigrationStatus,
    SpendLockReason,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_wallet_migration import AnchorWalletMigration
from app.db.models.transaction import Transaction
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
    TransactionType.wallet_funding,
)
_FLIGHT_STATUSES = (TransactionStatus.pending, TransactionStatus.processing)


class MigrationOutcome(str, enum.Enum):
    staged = "staged"  # balance above zero: credit staged, wallet locked
    completed_zero = "completed_zero"  # nothing to move: provider flipped
    already_migrated = "already_migrated"  # a migration row exists
    not_active = "not_active"  # Anchor account missing or not active
    not_paystack = "not_paystack"  # wallet is not on the Paystack rail
    in_flight = "in_flight"  # Paystack work still open: try later
    busy = "busy"  # the money lock is held: try later
    lock_unavailable = "lock_unavailable"  # Redis down: nothing done


# Outcomes that mean "nothing was done, a later pass may succeed".
RETRYABLE = frozenset(
    {MigrationOutcome.in_flight, MigrationOutcome.busy, MigrationOutcome.lock_unavailable}
)


def notify_account_moved(db: Session, user_id: UUID) -> None:
    """Call site for the ``anchor_account_moved`` notice (L14).

    TODO(Task 8): dispatch the push and email once per user (``notified_at``).
    Deliberately a no-op in Task 5, which adds no notification event."""
    return None


def has_paystack_work_in_flight(db: Session, user_id: UUID) -> bool:
    return (
        db.query(Transaction.id)
        .filter(
            Transaction.user_id == user_id,
            Transaction.type.in_(_PAYSTACK_FLIGHT_TYPES),
            Transaction.status.in_(_FLIGHT_STATUSES),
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
        self._now = now or (lambda: datetime.now(UTC))
        self._money = AnchorMoneyService(db, client, redis, now=self._now)
        self._wallet = WalletService(db=db)
        self._tx = TransactionService(db=db)

    async def migrate(self, user_id: UUID) -> MigrationOutcome:
        try:
            async with self._money.money_lock(user_id):
                return self._migrate_locked(user_id)
        except _LockBusy:
            return MigrationOutcome.busy
        except _LockUnavailable:
            return MigrationOutcome.lock_unavailable

    def _migrate_locked(self, user_id: UUID) -> MigrationOutcome:
        # A start-of-call read must not be served from a stale identity map.
        self._db.rollback()
        if (
            self._db.query(AnchorWalletMigration.id)
            .filter(AnchorWalletMigration.user_id == user_id)
            .first()
            is not None
        ):
            return MigrationOutcome.already_migrated
        status = (
            self._db.query(AnchorAccount.status).filter(AnchorAccount.user_id == user_id).first()
        )
        if status is None or status[0] != AnchorAccountStatus.active:
            return MigrationOutcome.not_active

        # Wallets are created lazily: an unborn wallet is a zero wallet.
        self._wallet.ensure_wallet(user_id)
        wallet = self._db.execute(
            select(Wallet)
            .where(Wallet.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()
        if wallet.provider != WalletProvider.paystack:
            self._db.rollback()
            return MigrationOutcome.not_paystack
        if has_paystack_work_in_flight(self._db, user_id):
            self._db.rollback()
            return MigrationOutcome.in_flight

        amount = Decimal(wallet.balance)
        kobo = _kobo(amount)
        now = self._now()
        try:
            if kobo <= 0:
                wallet.provider = WalletProvider.anchor
                self._db.add(
                    AnchorWalletMigration(
                        user_id=user_id,
                        amount_kobo=0,
                        status=MigrationStatus.completed,
                        created_at=now,
                        completed_at=now,
                    )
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
                self._db.add(
                    AnchorWalletMigration(
                        user_id=user_id,
                        amount_kobo=kobo,
                        book_transfer_id=book.id,
                        status=MigrationStatus.staged,
                        created_at=now,
                    )
                )
                self._db.commit()  # the after_commit hook enqueues the send
        except IntegrityError:
            # Another writer (a run without the Redis lock) got there first.
            self._db.rollback()
            return MigrationOutcome.already_migrated
        if kobo <= 0:
            self._notify_zero(user_id)
            return MigrationOutcome.completed_zero
        log.info("anchor_migration_staged kobo=%s", kobo)
        return MigrationOutcome.staged

    def _notify_zero(self, user_id: UUID) -> None:
        try:
            notify_account_moved(self._db, user_id)
        except Exception as exc:  # noqa: BLE001 - a notice never undoes a migration
            log.warning("anchor_migration: notify failed err=%s", type(exc).__name__)
