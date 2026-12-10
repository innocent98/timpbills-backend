# app/services/wallet_service.py
"""Wallet service — atomic credit/debit with row-level locking and KYC cap.

Balance invariants enforced here AND at the DB level (CHECK constraints
on wallets table). Never bypass this service to mutate a wallet.
"""
import enum
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models._enums import SpendLockReason, WalletProvider
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.models.wallet_credit_key import WalletCreditKey
from app.db.models.wallet_hold import WalletHold
from app.services.user_access_errors import NO_MONEY_OUT_STATES

# Naira max balance per KYC tier. Tier table decided by Adebayo on 2026-12-09
# (tiers 0 and 1: 200k, tier 2: 500k, tier 3: unlimited); it replaced the PRD §13
# caps (t0 50k, t1 300k). Only the max-balance cap is enforced here; per-transfer
# and daily limits live in ``outbound_limit_service``. `None` means "no cap".
_KYC_CAPS: dict[KycLevel, Decimal | None] = {
    KycLevel.tier_0: Decimal("200000.00"),
    KycLevel.tier_1: Decimal("200000.00"),
    KycLevel.tier_2: Decimal("500000.00"),
    KycLevel.tier_3: None,
}

# `balance_cap` is NOT NULL, NUMERIC(14,2) (12 integer digits + 2 decimal),
# so the absolute max representable value is 999_999_999_999.99. This
# sentinel is written for unlimited (tier_3) wallets — comfortably above
# any real balance, with headroom below the column's hard ceiling so we
# never sit exactly at the edge of precision.
_UNLIMITED_CAP = Decimal("900000000000.00")


def _resolve_cap(kyc_level: KycLevel) -> Decimal | None:
    """Cap for a KYC tier, or None if the tier is unlimited (tier_3)."""
    return _KYC_CAPS[kyc_level]


def balance_cap_for(kyc_level: KycLevel) -> Decimal | None:
    """Public read of a tier's max wallet balance (``None``: unlimited, tier 3)."""
    return _resolve_cap(kyc_level)


def live_cap_value(kyc_level: KycLevel) -> Decimal:
    """The tier's cap in the shape of the ``wallets.balance_cap`` column (the
    unlimited sentinel for tier 3).

    Use this, never a wallet row's stored ``balance_cap``: the column is
    rewritten only when a credit lands, so it keeps an old cap after a tier
    change or a change to ``_KYC_CAPS`` (2026-12: t0 50k to 200k, t1 300k to
    200k) until the next credit.
    """
    cap = _resolve_cap(kyc_level)
    return cap if cap is not None else _UNLIMITED_CAP


class ForcedDebit(enum.StrEnum):
    """Why a debit may go into money set aside in savings pockets (decision
    P12). Only debits that cannot be refused name one; an ordinary customer
    payment never does, so ``debit`` refuses it instead (lead condition 1).

    * ``anchor_mirror``: the mirror of money Anchor has already moved (book
      purchase, P2P out, NIP and its levy). Pre-checked by ``spendable_now``
      under the money lock, so it reaches pockets only if Anchor and the mirror
      disagreed.
    * ``anchor_correction``: Anchor completed after we closed or refunded
      (late completion, clawback of a refund).
    * ``reward_clawback``: a referral reward taken back.
    * ``refund_reversal``: a refund credited in error, taken back.
    """

    anchor_mirror = "anchor_mirror"
    anchor_correction = "anchor_correction"
    reward_clawback = "reward_clawback"
    refund_reversal = "refund_reversal"


class InsufficientBalance(Exception):
    pass


class KycCapExceeded(Exception):
    pass


class WalletKeyAlreadyApplied(Exception):
    """``debit`` was given an idempotency key that is already reserved: the
    debit already happened (or is being applied by another writer)."""


class WalletNotFound(Exception):
    pass


class OverCapPolicy(str, enum.Enum):
    """How credit() reacts when a credit would push balance past the KYC cap.

    RAISE  - checkout path (default). Raise KycCapExceeded; the caller returns
             422 and Paystack retries until ops raises the tier. Unchanged.
    LOCK   - transfer/DVA path. Landed money is never rejected: credit in full
             and lock outbound spend until the next KYC upgrade covers it.
    """
    RAISE = "raise"
    LOCK = "lock"


class WalletProviderChanged(Exception):
    """The wallet's provider is not the one the caller decided on before it
    took the row lock (a migration flipped it in between). Nothing was written;
    the row lock is still held, so the caller re-routes on the current rail."""

    def __init__(self, expected: WalletProvider, actual: WalletProvider) -> None:
        super().__init__(f"expected {expected.value}, wallet is {actual.value}")
        self.expected = expected
        self.actual = actual


class WalletSpendLocked(Exception):
    """Outbound money-move attempted while the wallet is spend-locked.

    ``reason`` is the wallet's lock reason (``over_cap`` or ``migrating``) so
    the API can say "balance is moving" instead of "above your KYC limit"."""

    def __init__(self, *args: object, reason: SpendLockReason | None = None) -> None:
        super().__init__(*args)
        self.reason = reason


class AccountRestricted(WalletSpendLocked):
    """Outbound money-move by a user whose access state is not ``active``
    (AML plan 4.1). A separate fact from the wallet's own lock: it is read from
    ``users.access_state`` and never written into ``wallets.spend_locked``, so a
    KYC upgrade or a migration unlock can never clear it, and lifting it never
    touches an ``over_cap`` lock (Review Focus 2). Mapped to 423
    ``ACCOUNT_RESTRICTED`` by ``spend_locked_error``."""

    def __init__(self, *args: object) -> None:
        super().__init__(*args, reason=None)


class WalletService:
    def __init__(self, *, db: Session) -> None:
        self._db = db

    def get_or_create(self, *, user_id: UUID) -> Wallet:
        w = self._db.query(Wallet).filter(Wallet.user_id == user_id).first()
        if w is None:
            user = self._db.query(User).filter(User.id == user_id).first()
            cap = _resolve_cap(user.kyc_level if user else KycLevel.tier_0)
            w = Wallet(
                user_id=user_id,
                balance=Decimal("0.00"),
                balance_cap=cap if cap is not None else _UNLIMITED_CAP,
            )
            self._db.add(w)
            self._db.commit()
            self._db.refresh(w)
        return w

    def balance(self, *, user_id: UUID) -> Decimal:
        w = self.get_or_create(user_id=user_id)
        return w.balance

    def credit(
        self,
        *,
        user_id: UUID,
        amount: Decimal,
        over_cap: OverCapPolicy = OverCapPolicy.RAISE,
        idempotency_key: str | None = None,
        commit: bool = True,
        expected_provider: WalletProvider | None = None,
    ) -> Decimal:
        """Credit atomically under SELECT … FOR UPDATE.

        ``expected_provider`` is for a caller that chose its rail BEFORE this
        row lock: the provider is re-read under the lock and a mismatch raises
        ``WalletProviderChanged`` before anything is written.

        ``over_cap`` selects the over-cap behaviour (see OverCapPolicy).
        Default RAISE keeps the checkout path identical to before.

        ``commit=False`` only flushes, so the caller can commit the credit
        together with its own state change (gift card refund + failed).

        ``idempotency_key`` makes the credit exactly-once. When supplied, a
        uniquely-constrained ``wallet_credit_keys`` marker is reserved in the
        SAME database transaction as the balance mutation below. A repeat call
        with the same key collides on the unique constraint and becomes a safe
        no-op that returns the current balance WITHOUT crediting again. This is
        the no-double-credit guard for the DVA funding path: the live webhook
        and the reconciliation sweep both pass ``tx.reference``, so whichever
        credits first wins and the other is a no-op. Callers that omit the key
        (checkout, refund credits) keep their previous behaviour unchanged.
        """
        q = self._db.query(Wallet).filter(Wallet.user_id == user_id).with_for_update()
        if expected_provider is not None:
            q = q.execution_options(populate_existing=True)
        w = q.first()
        if w is None:
            w = self.get_or_create(user_id=user_id)
            w = (
                self._db.query(Wallet)
                .filter(Wallet.id == w.id)
                .with_for_update()
                .execution_options(populate_existing=True)
                .first()
            )
        if expected_provider is not None and w.provider != expected_provider:
            raise WalletProviderChanged(expected_provider, w.provider)

        # Refresh cap from user's current KYC level. `cap is None` means
        # unlimited (tier_3) — no user record is the only case that falls
        # back to the wallet's already-stored cap.
        user = self._db.query(User).filter(User.id == user_id).first()
        if user is not None:
            cap = _resolve_cap(user.kyc_level)
            w.balance_cap = cap if cap is not None else _UNLIMITED_CAP
        else:
            cap = w.balance_cap

        # Reserve the idempotency marker AFTER the wallet is locked and BEFORE
        # the balance mutation, so it commits atomically with the balance
        # change at the single self._db.commit() below. A collision means this
        # exact credit already landed: roll back (nothing was mutated) and
        # return the current balance as a no-op.
        if idempotency_key is not None:
            self._db.add(
                WalletCreditKey(key=idempotency_key, user_id=user_id, amount=amount)
            )
            try:
                self._db.flush()
            except IntegrityError:
                self._db.rollback()
                existing = (
                    self._db.query(Wallet)
                    .filter(Wallet.user_id == user_id)
                    .first()
                )
                return existing.balance if existing is not None else Decimal("0.00")

        new_balance = w.balance + amount
        if cap is not None and new_balance > cap:
            if over_cap == OverCapPolicy.RAISE:
                raise KycCapExceeded(
                    f"new balance {new_balance} exceeds cap {cap}"
                )
            # LOCK: credit in full, never reject landed money; gate outbound.
            w.balance = new_balance
            if not (w.spend_locked and w.spend_locked_reason == SpendLockReason.migrating):
                # A balance move to Anchor in flight keeps its own reason: the
                # lock must hold until Anchor has the money, and completion
                # re-checks the cap.
                w.spend_locked_reason = SpendLockReason.over_cap
            w.spend_locked = True
        else:
            w.balance = new_balance
        if commit:
            self._db.commit()
        else:
            self._db.flush()
        return new_balance

    def debit(
        self,
        *,
        user_id: UUID,
        amount: Decimal,
        idempotency_key: str | None = None,
        commit: bool = True,
        paystack_rail_only: bool = False,
        expected_provider: WalletProvider | None = None,
        respect_holds: bool = False,
        forced: ForcedDebit | None = None,
    ) -> Decimal:
        """Debit atomically. Raises InsufficientBalance.

        Savings pockets: a debit that would leave the balance below
        ``pockets_total`` is refused (``InsufficientBalance``, nothing moves)
        unless the caller names why it cannot be refused (``forced``). A forced
        debit then takes the gap back from pockets under this row lock
        (``cover_shortfall``), which alerts ops with the cause.

        ``respect_holds`` (AML Task 6b): a customer-started spend checks the
        AVAILABLE balance (balance minus active wallet holds) under the same row
        lock the hold placement takes, so a spend and a hold can never both
        pass. Leave it False where money has already left elsewhere (the Anchor
        mirror debit after a completed book transfer): refusing there would
        only hide a debit that happened.

        ``expected_provider``: as in ``credit``, re-checked after the row lock;
        a mismatch raises ``WalletProviderChanged`` and nothing is written.

        ``paystack_rail_only`` is for the Paystack-path purchase, which chose its
        rail BEFORE taking this row lock. If a balance migration flipped the
        wallet to Anchor (or locked it) in between, the debit is refused with
        ``WalletSpendLocked`` and nothing moves: debiting the mirror alone
        would leave it below Anchor. Anchor-path callers (the mirror follows
        Anchor) leave it False.

        ``idempotency_key`` reserves a ``wallet_credit_keys`` marker in the same
        DB transaction, exactly like ``credit``: a repeat with the same key is a
        ``WalletKeyAlreadyApplied`` (never a silent success, so a caller cannot
        mistake "already applied" for "debited"). A key already present is
        detected up front (no rollback). Only a lost insert race hits the
        collision branch, which, as in ``credit``, rolls back the WHOLE session
        before raising, so callers check the key themselves before staging.

        ``commit=False`` only flushes, so the caller can commit the debit with
        its own state change. Defaults keep every existing caller unchanged.
        """
        w = (
            self._db.query(Wallet)
            .filter(Wallet.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
            .first()
        )
        if (
            paystack_rail_only
            and w is not None
            and (w.provider != WalletProvider.paystack or w.spend_locked)
        ):
            self._db.rollback()
            raise WalletSpendLocked(
                "wallet moved rails before the debit", reason=w.spend_locked_reason
            )
        if expected_provider is not None and w is not None and w.provider != expected_provider:
            raise WalletProviderChanged(expected_provider, w.provider)
        if idempotency_key is not None and (
            self._db.query(WalletCreditKey.id)
            .filter(WalletCreditKey.key == idempotency_key)
            .first()
            is not None
        ):
            raise WalletKeyAlreadyApplied(idempotency_key)
        if w is None or w.balance < amount:
            raise InsufficientBalance()
        if forced is None and w.balance - (w.pockets_total or 0) < amount:
            # Money set aside in pockets is never spent by an ordinary debit,
            # whatever the caller asked about holds.
            raise InsufficientBalance()
        if (
            respect_holds
            and w.balance - self.held_total(user_id=user_id) - (w.pockets_total or 0) < amount
        ):
            raise InsufficientBalance()
        if idempotency_key is not None:
            self._db.add(WalletCreditKey(key=idempotency_key, user_id=user_id, amount=amount))
            try:
                self._db.flush()
            except IntegrityError:
                self._db.rollback()
                raise WalletKeyAlreadyApplied(idempotency_key) from None
        w.balance = w.balance - amount
        if (w.pockets_total or 0) > w.balance:
            # Only reachable with ``forced`` (or a ledger that had already
            # drifted, where ``forced`` is set too, since anything else was
            # refused above): take the gap back from pockets under this same
            # row lock (decision P12).
            from app.services.pocket_service import cover_shortfall  # noqa: PLC0415

            cover_shortfall(self._db, w, cause=forced)
        if commit:
            self._db.commit()
        else:
            self._db.flush()
        return w.balance

    def _lock_wallet(self, user_id: UUID) -> Wallet | None:
        return (
            self._db.query(Wallet)
            .filter(Wallet.user_id == user_id)
            .with_for_update()
            .populate_existing()
            .first()
        )

    def lock_wallets(self, user_ids) -> None:
        """Take the row locks of several wallets in ascending ``user_id`` order,
        so two people paying each other at once cannot deadlock."""
        for uid in sorted(set(user_ids)):
            self._lock_wallet(uid)

    def ensure_wallet(self, user_id: UUID) -> None:
        """Create the wallet row if missing, flush-only (never commits).
        ``get_or_create`` commits, which must never happen in the middle of a
        money write."""
        if self._db.query(Wallet.id).filter(Wallet.user_id == user_id).first():
            return
        user = self._db.query(User).filter(User.id == user_id).first()
        cap = _resolve_cap(user.kyc_level if user else KycLevel.tier_0)
        self._db.add(
            Wallet(
                user_id=user_id,
                balance=Decimal("0.00"),
                balance_cap=cap if cap is not None else _UNLIMITED_CAP,
            )
        )
        self._db.flush()

    def projected_cap_headroom(self, user_id: UUID) -> Decimal | None:
        """Room left under the KYC cap once every Anchor credit still owed to
        the wallet (outbox rows queued or sending) has landed. ``None`` means
        unlimited (tier 3). May be negative."""
        from app.db.models._enums import BookDirection, BookPurpose, BookStatus
        from app.db.models.anchor_book_transfer import AnchorBookTransfer

        user = self._db.query(User).filter(User.id == user_id).first()
        if user is None:
            return None
        cap = _resolve_cap(user.kyc_level)
        if cap is None:
            return None
        w = self._db.query(Wallet).filter(Wallet.user_id == user_id).first()
        balance = w.balance if w is not None else Decimal("0.00")
        owed_kobo = sum(
            r[0]
            for r in self._db.query(AnchorBookTransfer.amount_kobo)
            .filter(
                AnchorBookTransfer.user_id == user_id,
                AnchorBookTransfer.direction == BookDirection.credit,
                AnchorBookTransfer.status.in_((BookStatus.queued, BookStatus.sending)),
                # A migration credit never lands in the mirror (it already
                # holds the money), so it is not owed headroom.
                AnchorBookTransfer.purpose != BookPurpose.migration,
            )
            .all()
        )
        return cap - balance - Decimal(owed_kobo) / 100

    def held_total(self, *, user_id: UUID, now: datetime | None = None) -> Decimal:
        """Sum of the user's active wallet holds (AML Task 6b): not released
        and not past an expiry the placer set."""
        now = now or datetime.now(UTC)
        total = (
            self._db.query(func.coalesce(func.sum(WalletHold.amount), 0))
            .filter(
                WalletHold.user_id == user_id,
                WalletHold.released_at.is_(None),
                or_(WalletHold.expires_at.is_(None), WalletHold.expires_at > now),
            )
            .scalar()
        )
        return Decimal(total or 0).quantize(Decimal("0.01"))

    def notified_held_total(self, *, user_id: UUID, now: datetime | None = None) -> Decimal:
        """The active holds the customer was told about (``notify`` on): the
        neutral "amount on hold" line. A hold placed with notify off still
        lowers available balance but is never named to the customer."""
        now = now or datetime.now(UTC)
        total = (
            self._db.query(func.coalesce(func.sum(WalletHold.amount), 0))
            .filter(
                WalletHold.user_id == user_id,
                WalletHold.notify.is_(True),
                WalletHold.released_at.is_(None),
                or_(WalletHold.expires_at.is_(None), WalletHold.expires_at > now),
            )
            .scalar()
        )
        return Decimal(total or 0).quantize(Decimal("0.01"))

    def available_balance(
        self, *, user_id: UUID, now: datetime | None = None, shown: bool = False
    ) -> Decimal:
        """Balance minus active wallet holds minus money set aside in savings
        pockets, never below zero. The one place that subtracts everything not
        spendable (AML plan 4.2, pockets plan 4.1): every outbound pre-check
        uses it, so a partial hold stops exactly the held amount on every rail
        and pocket money is never spendable.

        ``shown=True`` is the figure the customer is shown: only the holds they
        were told about are subtracted, so a silent hold (notify off) cannot be
        inferred from ``balance - available`` (AML N5). Spending into it still
        gets the plain 402. Never use ``shown=True`` for a spend check. Its uses
        are the wallet and pocket answers, and the savings pocket deposit cap:
        pocket money stays in the account, so the hold is not weakened, and a
        free, reversible move must not reveal a silent hold."""
        w = (
            self._db.query(Wallet.balance, Wallet.pockets_total)
            .filter(Wallet.user_id == user_id)
            .first()
        )
        if w is None:
            return Decimal("0.00")
        held = (
            self.notified_held_total(user_id=user_id, now=now)
            if shown
            else self.held_total(user_id=user_id, now=now)
        )
        return max(Decimal(w[0]) - held - Decimal(w[1] or 0), Decimal("0.00"))

    def raise_if_spend_locked(self, *, user_id: UUID) -> None:
        """Guard for every outbound money-move. Raises ``AccountRestricted``
        when an admin has restricted, suspended or closed the user (checked
        first: it is the stronger fact), else ``WalletSpendLocked`` when the
        wallet is locked (over-cap landed money awaiting a KYC upgrade, or a
        balance migration)."""
        state = (
            self._db.query(User.access_state).filter(User.id == user_id).scalar()
        )
        if state in NO_MONEY_OUT_STATES:
            raise AccountRestricted("user access state blocks money out")
        w = self._db.query(Wallet).filter(Wallet.user_id == user_id).first()
        if w is not None and w.spend_locked:
            raise WalletSpendLocked(
                "wallet is spend-locked pending a KYC upgrade", reason=w.spend_locked_reason
            )

    def clear_spend_lock_if_within_cap(self, *, user_id: UUID) -> bool:
        """Clear an over-cap spend-lock when the user's current KYC cap now
        covers the balance. Called after a tier upgrade. Returns True if the
        lock was cleared, False if it was left in place or absent."""
        w = (
            self._db.query(Wallet)
            .filter(Wallet.user_id == user_id)
            .with_for_update()
            .first()
        )
        if (
            w is None
            or not w.spend_locked
            or w.spend_locked_reason != SpendLockReason.over_cap
        ):
            return False
        user = self._db.query(User).filter(User.id == user_id).first()
        cap = _resolve_cap(user.kyc_level) if user is not None else w.balance_cap
        if cap is None or w.balance <= cap:
            w.spend_locked = False
            w.spend_locked_reason = None
            self._db.commit()
            return True
        return False
