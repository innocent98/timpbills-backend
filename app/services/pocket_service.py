"""Savings pockets on our own ledger (savings pockets plan 4.3, Task P2).

A pocket is an earmark inside the user's one Anchor account. Nothing here calls
Anchor and nothing here changes ``wallets.balance``: a move into a pocket raises
``wallets.pockets_total`` and the pocket's balance, a move out lowers them, and
``WalletService.available_balance`` (balance minus holds minus pockets) is what
every outbound path lets the user spend.

Lock order, everywhere: the per user money lock (Redis, the one every send
takes), then the wallet row (``FOR UPDATE``), then pocket rows. A send and a
pocket deposit therefore cannot interleave, and the shortfall rule (which runs
inside ``WalletService.debit`` with the wallet row already locked) takes pocket
rows after the wallet row like everyone else.

Holds come before pockets: a deposit needs ``available_balance`` (which already
subtracts active holds) minus money still in flight to Anchor to cover it.

Pocket names are user text. They go in the transaction ``meta`` (History shows
"Saved to Rent") but never into logs or ops alerts; those carry ids and kobo.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import (
    PocketColour,
    PocketEntryKind,
    PocketStatus,
    TransactionStatus,
    TransactionType,
    UserAccessState,
    WalletProvider,
)
from app.db.models.savings_pocket import (
    POCKET_NAME_MAX,
    POCKET_NAME_MIN,
    POCKET_TARGET_MAX,
    SavingsPocket,
)
from app.db.models.savings_pocket_entry import SavingsPocketEntry
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services import transaction_facts_service as facts
from app.services.app_setting_service import AppSettingService
from app.services.ops_alerts import OpsAlertKind, flag_tx_for_ops
from app.services.setting_bounds import PocketLimits, read_pocket_limits
from app.services.transaction_service import TransactionService
from app.services.user_access_errors import ACCOUNT_RESTRICTED_MESSAGE

_CENT = Decimal("0.01")
_ZERO = Decimal("0.00")
POCKET_REFERENCE_PREFIX = "TMPK"
SHORTFALL_REASON = "balance_correction"

# Suspended and closed users cannot sign in; restricted users may move money
# between their balance and pockets both ways (decision P11: nothing leaves).
_NO_POCKET_STATES = frozenset({UserAccessState.suspended, UserAccessState.closed})


class PocketError(Exception):
    """A refusal the API maps 1:1 to ``{"code", "message"}`` and ``status``."""

    def __init__(self, code: str, status: int, message: str) -> None:
        super().__init__(code)
        self.code, self.status, self.message = code, status, message


def _err(code: str) -> PocketError:
    status, message = ERRORS[code]
    return PocketError(code, status, message)


# Customer copy: no dashes, no interest words, never a reason for a hold.
ERRORS: dict[str, tuple[int, str]] = {
    "FEATURE_DISABLED": (403, "Pockets are not available right now."),
    "POCKETS_NOT_AVAILABLE": (403, "Pockets will be ready after your account upgrade."),
    "ACCOUNT_RESTRICTED": (423, ACCOUNT_RESTRICTED_MESSAGE),
    "POCKET_NAME_INVALID": (400, "Give your pocket a name of 2 to 30 characters."),
    "POCKET_TARGET_INVALID": (400, "Enter a target amount in naira and kobo."),
    "POCKET_TARGET_TOO_LOW": (400, "Your target must be at least ₦{min_target}."),
    "POCKET_TARGET_TOO_HIGH": (400, "Your target must be at most ₦100,000,000."),
    "POCKET_COLOUR_INVALID": (400, "Choose one of the pocket colours."),
    "POCKET_AMOUNT_INVALID": (400, "Enter an amount in naira and kobo."),
    "POCKET_AMOUNT_TOO_LOW": (400, "Add at least ₦{min_deposit} at a time."),
    "POCKET_LIMIT_REACHED": (409, "You can have up to {max_open} pockets."),
    "POCKET_NOT_FOUND": (404, "We could not find that pocket."),
    "POCKET_CLOSED": (409, "This pocket has been deleted."),
    "POCKET_EMPTY": (422, "There is no money in this pocket."),
    "POCKET_AMOUNT_ABOVE_BALANCE": (422, "That is more than this pocket holds."),
    "INSUFFICIENT_BALANCE": (402, "Wallet balance is not enough for this purchase"),
    "POCKET_KEY_REUSED": (409, "This request was already used for a different move."),
    "TX_IN_FLIGHT": (409, "Transaction is still being processed; retry shortly"),
    "SERVICE_UNAVAILABLE": (503, "This service is not available right now"),
}


def _fmt_naira(value: Decimal) -> str:
    return f"{value:,.0f}" if value == value.to_integral_value() else f"{value:,.2f}"


def _limit_err(code: str, limits: PocketLimits) -> PocketError:
    status, message = ERRORS[code]
    return PocketError(
        code,
        status,
        message.format(
            min_target=_fmt_naira(limits.min_target),
            min_deposit=_fmt_naira(limits.min_deposit),
            max_open=limits.max_open,
        ),
    )


@dataclass
class MoveResult:
    pocket: SavingsPocket
    moved: Decimal
    transaction: Transaction | None
    available_balance: Decimal
    replayed: bool = False


# ── validation ───────────────────────────────────────────────────────────────

_SPACES = re.compile(r"\s+")


def clean_name(raw: Any) -> str:
    """Trim, collapse inner whitespace, refuse control and format characters
    and anything outside 2 to 30 characters."""
    if not isinstance(raw, str):
        raise _err("POCKET_NAME_INVALID")
    name = _SPACES.sub(" ", raw).strip()
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co", "Cn") for ch in name):
        raise _err("POCKET_NAME_INVALID")
    if not POCKET_NAME_MIN <= len(name) <= POCKET_NAME_MAX:
        raise _err("POCKET_NAME_INVALID")
    return name


def _money(raw: Any, code: str) -> Decimal:
    """A positive naira amount with at most two decimal places. A JSON number
    arrives as a float: ``str`` gives its shortest round trip text (1000.5 ->
    "1000.5"), so it is read as the decimal the app sent, never as binary."""
    if isinstance(raw, bool) or not isinstance(raw, Decimal | int | float | str):
        raise _err(code)
    try:
        value = Decimal(str(raw).strip())
    except InvalidOperation:
        raise _err(code) from None
    if not value.is_finite() or value <= 0 or value != value.quantize(_CENT):
        raise _err(code)
    return value.quantize(_CENT)


def clean_target(raw: Any, limits: PocketLimits) -> Decimal:
    target = _money(raw, "POCKET_TARGET_INVALID")
    if target < limits.min_target:
        raise _limit_err("POCKET_TARGET_TOO_LOW", limits)
    if target > POCKET_TARGET_MAX:
        raise _err("POCKET_TARGET_TOO_HIGH")
    return target


def clean_colour(raw: Any) -> str:
    try:
        return PocketColour(raw).value
    except ValueError:
        raise _err("POCKET_COLOUR_INVALID") from None


# ── after commit notices ─────────────────────────────────────────────────────

_AFTER_COMMIT_KEY = "pocket_after_commit"
_HOOKED_KEY = "pocket_after_commit_hooked"


def _drain(session: Session) -> None:
    for callback in session.info.pop(_AFTER_COMMIT_KEY, []):
        try:
            callback()
        except Exception as exc:  # noqa: BLE001 - a notice never undoes money
            log.warning("pocket after commit callback failed err={}", type(exc).__name__)


def _discard(session: Session, *_args: Any) -> None:
    session.info.pop(_AFTER_COMMIT_KEY, None)


def after_commit(db: Session, callback: Callable[[], None]) -> None:
    """Run ``callback`` once the current transaction commits; drop it if the
    transaction rolls back (so a refused debit never sends a notice)."""
    if not db.info.get(_HOOKED_KEY):
        event.listen(db, "after_commit", _drain)
        event.listen(db, "after_rollback", _discard)
        db.info[_HOOKED_KEY] = True
    db.info.setdefault(_AFTER_COMMIT_KEY, []).append(callback)


def _send_shortfall_notice(user_id: UUID, amount: Decimal) -> None:
    from app.services.notification_service import (  # noqa: PLC0415
        NotificationEvent,
        _dispatch_safely,
    )

    # Push and inbox only (no email): neutral words, no reason.
    _dispatch_safely(
        user_id, None, NotificationEvent.pocket_shortfall, {"amount": _fmt_naira(amount)}
    )


# ── the shortfall rule (decision P12) ────────────────────────────────────────


def cover_shortfall(db: Session, wallet: Wallet, *, now: datetime | None = None) -> Decimal:
    """Restore ``pockets_total <= balance`` after a debit we could not refuse.

    The caller holds ``wallet``'s row lock and commits. Takes the gap from open
    pockets, the most recently created first, each with a ``shortfall`` entry
    and a ``pocket_withdrawal`` transaction (``meta.reason =
    "balance_correction"``) flagged for ops. Queues one neutral notice to the
    user after commit. Returns the amount moved back to the balance.
    """
    total = Decimal(wallet.pockets_total or 0)
    balance = Decimal(wallet.balance or 0)
    gap = total - balance
    if gap <= 0:
        return _ZERO
    now = now or datetime.now(UTC)
    pockets = (
        db.query(SavingsPocket)
        .filter(
            SavingsPocket.user_id == wallet.user_id,
            SavingsPocket.status == PocketStatus.open.value,
            SavingsPocket.balance > 0,
        )
        .order_by(SavingsPocket.created_at.desc(), SavingsPocket.id.desc())
        .with_for_update()
        .populate_existing()
        .all()
    )
    txs = TransactionService(db=db)
    taken = _ZERO
    touched = 0
    for pocket in pockets:
        if taken >= gap:
            break
        take = min(Decimal(pocket.balance), gap - taken)
        pocket.balance = Decimal(pocket.balance) - take
        tx = _record_move(
            db,
            txs,
            pocket,
            kind=PocketEntryKind.shortfall,
            tx_type=TransactionType.pocket_withdrawal,
            amount=take,
            key=None,
            extra_meta={"reason": SHORTFALL_REASON},
        )
        flag_tx_for_ops(
            db,
            tx,
            OpsAlertKind.pocket_shortfall,
            detail=f"user={wallet.user_id} pocket={pocket.id} kobo={int(take * 100)}",
        )
        taken += take
        touched += 1
    wallet.pockets_total = total - taken
    if wallet.pockets_total > balance:
        # pockets_total was above the sum of open pockets: the ledger is out
        # of step. available_balance already floors at zero; the nightly check
        # names it. Ids and kobo only.
        log.error(
            "pocket_shortfall_uncovered user={} pockets_total_kobo={} balance_kobo={}",
            wallet.user_id,
            int(Decimal(wallet.pockets_total) * 100),
            int(balance * 100),
        )
    log.error(
        "ops_alert kind=pocket_shortfall user={} moved_kobo={} pockets={}",
        wallet.user_id,
        int(taken * 100),
        touched,
    )
    db.flush()
    if taken > 0:
        user_id = wallet.user_id
        after_commit(db, lambda: _send_shortfall_notice(user_id, taken))
    return taken


def _record_move(
    db: Session,
    txs: TransactionService,
    pocket: SavingsPocket,
    *,
    kind: PocketEntryKind,
    tx_type: TransactionType,
    amount: Decimal,
    key: str | None,
    extra_meta: dict | None = None,
) -> Transaction:
    """Stage the transaction (``success`` at once) and the ledger entry."""
    meta = {
        "pocket_id": str(pocket.id),
        "pocket_name": pocket.name,
        "pocket_colour": pocket.colour,
        **(extra_meta or {}),
    }
    tx = txs.create(
        user_id=pocket.user_id,
        type=tx_type,
        amount=amount,
        meta=meta,
        commit=False,
        reference_prefix=POCKET_REFERENCE_PREFIX,
        counterparty=facts.Counterparty(key=f"pocket:{pocket.id}"),
    )
    txs.transition(
        tx, to_status=TransactionStatus.success, reason=f"pocket_{kind.value}", commit=False
    )
    db.add(
        SavingsPocketEntry(
            pocket_id=pocket.id,
            user_id=pocket.user_id,
            kind=kind.value,
            amount=amount,
            pocket_balance_after=pocket.balance,
            transaction_id=tx.id,
            idempotency_key=key,
        )
    )
    db.flush()
    return tx


# ── the service ──────────────────────────────────────────────────────────────


class PocketService:
    def __init__(
        self,
        db: Session,
        redis: Any,
        *,
        now: Callable[[], datetime] | None = None,
        money: Any = None,
    ) -> None:
        from app.services.anchor_money_service import AnchorMoneyService  # noqa: PLC0415
        from app.services.wallet_service import WalletService  # noqa: PLC0415

        self._db = db
        self._now = now or (lambda: datetime.now(UTC))
        self._money = money or AnchorMoneyService(db, None, redis, now=self._now)
        self._wallet = WalletService(db=db)
        self._tx = TransactionService(db=db)

    # ── reads ────────────────────────────────────────────────────────────────

    def limits(self) -> PocketLimits:
        return read_pocket_limits(AppSettingService(db=self._db))

    def list_open(self, user_id: UUID) -> list[SavingsPocket]:
        return (
            self._db.query(SavingsPocket)
            .filter(
                SavingsPocket.user_id == user_id, SavingsPocket.status == PocketStatus.open.value
            )
            .order_by(SavingsPocket.created_at.asc(), SavingsPocket.id.asc())
            .all()
        )

    def get_open(self, user_id: UUID, pocket_id: UUID) -> SavingsPocket:
        pocket = self._db.get(SavingsPocket, pocket_id)
        if pocket is None or pocket.user_id != user_id:
            raise _err("POCKET_NOT_FOUND")
        if pocket.status != PocketStatus.open.value:
            raise _err("POCKET_CLOSED")
        return pocket

    def recent_entries(self, pocket_id: UUID, limit: int = 20) -> list[SavingsPocketEntry]:
        return (
            self._db.query(SavingsPocketEntry)
            .filter(SavingsPocketEntry.pocket_id == pocket_id)
            .order_by(SavingsPocketEntry.created_at.desc(), SavingsPocketEntry.id.desc())
            .limit(limit)
            .all()
        )

    def available_balance(self, user_id: UUID) -> Decimal:
        return self._wallet.available_balance(user_id=user_id)

    # ── guards ───────────────────────────────────────────────────────────────

    @staticmethod
    def _require_enabled() -> None:
        if not settings.POCKETS_ENABLED:
            raise _err("FEATURE_DISABLED")

    def _require_user(self, user_id: UUID) -> User:
        user = self._db.get(User, user_id)
        if user is None or user.access_state in _NO_POCKET_STATES:
            raise _err("ACCOUNT_RESTRICTED")
        return user

    def _lock_wallet(self, user_id: UUID, *, anchor_only: bool) -> Wallet:
        wallet = (
            self._db.query(Wallet)
            .filter(Wallet.user_id == user_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if wallet is None or (anchor_only and wallet.provider != WalletProvider.anchor):
            # Decision P13: Anchor wallets only.
            raise _err("POCKETS_NOT_AVAILABLE")
        return wallet

    def _lock_pocket(self, user_id: UUID, pocket_id: UUID) -> SavingsPocket:
        pocket = (
            self._db.query(SavingsPocket)
            .filter(SavingsPocket.id == pocket_id, SavingsPocket.user_id == user_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if pocket is None:
            raise _err("POCKET_NOT_FOUND")
        if pocket.status != PocketStatus.open.value:
            raise _err("POCKET_CLOSED")
        return pocket

    async def _locked(self, user_id: UUID, work: Callable[[], Any]) -> Any:
        """Run ``work`` under the per user money lock. A refusal inside rolls
        back the session so no row lock outlives the request."""
        from app.services.anchor_money_service import _LockBusy, _LockUnavailable  # noqa: PLC0415

        try:
            async with self._money.money_lock(user_id):
                try:
                    return work()
                except PocketError:
                    self._db.rollback()
                    raise
        except _LockBusy:
            raise _err("TX_IN_FLIGHT") from None
        except _LockUnavailable:
            raise _err("SERVICE_UNAVAILABLE") from None

    def _replay(
        self,
        user_id: UUID,
        key: str | None,
        pocket_id: UUID,
        kinds: tuple[PocketEntryKind, ...],
        amount: Decimal | None,
    ) -> MoveResult | None:
        if key is None:
            return None
        entry = (
            self._db.query(SavingsPocketEntry)
            .filter(
                SavingsPocketEntry.user_id == user_id, SavingsPocketEntry.idempotency_key == key
            )
            .first()
        )
        if entry is None:
            return None
        if (
            entry.pocket_id != pocket_id
            or entry.kind not in {k.value for k in kinds}
            or (amount is not None and Decimal(entry.amount) != amount)
        ):
            raise _err("POCKET_KEY_REUSED")
        pocket = self._db.get(SavingsPocket, pocket_id)
        tx = self._db.get(Transaction, entry.transaction_id) if entry.transaction_id else None
        return MoveResult(
            pocket=pocket,
            moved=Decimal(entry.amount),
            transaction=tx,
            available_balance=self.available_balance(user_id),
            replayed=True,
        )

    # ── create and edit ──────────────────────────────────────────────────────

    def create(self, user_id: UUID, *, name: Any, target_amount: Any, colour: Any) -> SavingsPocket:
        self._require_enabled()
        self._require_user(user_id)
        limits = self.limits()
        clean = clean_name(name)
        target = clean_target(target_amount, limits)
        colour_value = clean_colour(colour)
        try:
            # The wallet row lock serialises two creates of the same user, so
            # the open count cannot pass the limit.
            self._lock_wallet(user_id, anchor_only=True)
            open_count = (
                self._db.query(SavingsPocket)
                .filter(
                    SavingsPocket.user_id == user_id,
                    SavingsPocket.status == PocketStatus.open.value,
                )
                .count()
            )
            if open_count >= limits.max_open:
                raise _limit_err("POCKET_LIMIT_REACHED", limits)
        except PocketError:
            self._db.rollback()
            raise
        pocket = SavingsPocket(
            user_id=user_id,
            name=clean,
            target_amount=target,
            colour=colour_value,
            balance=_ZERO,
            status=PocketStatus.open.value,
        )
        self._db.add(pocket)
        self._db.commit()
        log.info("pocket_created user={} pocket={}", user_id, pocket.id)
        return pocket

    def update(
        self,
        user_id: UUID,
        pocket_id: UUID,
        *,
        name: Any = None,
        target_amount: Any = None,
        colour: Any = None,
    ) -> SavingsPocket:
        self._require_enabled()
        self._require_user(user_id)
        limits = self.limits()
        try:
            pocket = self._lock_pocket(user_id, pocket_id)
            if name is not None:
                pocket.name = clean_name(name)
            if target_amount is not None:
                pocket.target_amount = clean_target(target_amount, limits)
            if colour is not None:
                pocket.colour = clean_colour(colour)
        except PocketError:
            self._db.rollback()
            raise
        self._mark_goal(pocket)
        self._db.commit()
        return pocket

    def _mark_goal(self, pocket: SavingsPocket) -> None:
        """Decision P7: set once, the first time the balance reaches the target."""
        if pocket.goal_reached_at is None and Decimal(pocket.balance) >= Decimal(
            pocket.target_amount
        ):
            pocket.goal_reached_at = self._now()

    # ── money moves ──────────────────────────────────────────────────────────

    async def deposit(
        self, user_id: UUID, pocket_id: UUID, amount: Any, *, key: str | None
    ) -> MoveResult:
        """Balance -> pocket. The PIN is checked by the caller (the route)."""
        self._require_enabled()
        self._require_user(user_id)
        limits = self.limits()
        value = _money(amount, "POCKET_AMOUNT_INVALID")
        if value < limits.min_deposit:
            raise _limit_err("POCKET_AMOUNT_TOO_LOW", limits)

        def work() -> MoveResult:
            replay = self._replay(user_id, key, pocket_id, (PocketEntryKind.deposit,), value)
            if replay is not None:
                return replay
            wallet = self._lock_wallet(user_id, anchor_only=True)
            pocket = self._lock_pocket(user_id, pocket_id)
            # Holds first (available_balance subtracts them and every pocket),
            # then anything already promised to Anchor but not yet in the mirror.
            spendable = self._wallet.available_balance(user_id=user_id) - (
                self._money.in_flight_outbound_total(user_id)
            )
            if spendable < value:
                raise _err("INSUFFICIENT_BALANCE")
            pocket.balance = Decimal(pocket.balance) + value
            wallet.pockets_total = Decimal(wallet.pockets_total) + value
            self._mark_goal(pocket)
            tx = _record_move(
                self._db,
                self._tx,
                pocket,
                kind=PocketEntryKind.deposit,
                tx_type=TransactionType.pocket_deposit,
                amount=value,
                key=key,
            )
            return self._commit_move(user_id, pocket, value, tx)

        return await self._locked(user_id, work)

    async def withdraw(
        self, user_id: UUID, pocket_id: UUID, amount: Any = None, *, key: str | None
    ) -> MoveResult:
        """Pocket -> balance; ``amount`` None means everything (decision P4).
        No PIN (P3) and allowed while the flag is off (rollback must never
        strand money; plan 9)."""
        self._require_user(user_id)
        value = None if amount is None else _money(amount, "POCKET_AMOUNT_INVALID")

        def work() -> MoveResult:
            replay = self._replay(user_id, key, pocket_id, (PocketEntryKind.withdrawal,), value)
            if replay is not None:
                return replay
            wallet = self._lock_wallet(user_id, anchor_only=False)
            pocket = self._lock_pocket(user_id, pocket_id)
            held = Decimal(pocket.balance)
            take = held if value is None else value
            if take <= 0:
                raise _err("POCKET_EMPTY")
            if take > held:
                raise _err("POCKET_AMOUNT_ABOVE_BALANCE")
            pocket.balance = held - take
            wallet.pockets_total = max(Decimal(wallet.pockets_total) - take, _ZERO)
            tx = _record_move(
                self._db,
                self._tx,
                pocket,
                kind=PocketEntryKind.withdrawal,
                tx_type=TransactionType.pocket_withdrawal,
                amount=take,
                key=key,
            )
            return self._commit_move(user_id, pocket, take, tx)

        return await self._locked(user_id, work)

    async def close(self, user_id: UUID, pocket_id: UUID) -> MoveResult:
        """Delete a pocket (decision P8): whatever is in it goes back to the
        balance, then the pocket is closed, in one transaction."""
        self._require_user(user_id)

        def work() -> MoveResult:
            wallet = self._lock_wallet(user_id, anchor_only=False)
            pocket = self._lock_pocket(user_id, pocket_id)
            held = Decimal(pocket.balance)
            tx = None
            if held > 0:
                pocket.balance = _ZERO
                wallet.pockets_total = max(Decimal(wallet.pockets_total) - held, _ZERO)
                tx = _record_move(
                    self._db,
                    self._tx,
                    pocket,
                    kind=PocketEntryKind.close,
                    tx_type=TransactionType.pocket_withdrawal,
                    amount=held,
                    key=None,
                    extra_meta={"reason": "pocket_deleted"},
                )
            pocket.status = PocketStatus.closed.value
            pocket.closed_at = self._now()
            return self._commit_move(user_id, pocket, held, tx)

        return await self._locked(user_id, work)

    def _commit_move(
        self, user_id: UUID, pocket: SavingsPocket, moved: Decimal, tx: Transaction | None
    ) -> MoveResult:
        try:
            self._db.commit()
        except IntegrityError:
            # Only the per user idempotency key can collide here, and the money
            # lock makes even that a lost race of the same request.
            self._db.rollback()
            raise _err("TX_IN_FLIGHT") from None
        return MoveResult(
            pocket=pocket,
            moved=moved,
            transaction=tx,
            available_balance=self.available_balance(user_id),
        )


def close_empty_pockets(db: Session, user_id: UUID, *, now: datetime | None = None) -> int:
    """Account deletion (plan 4.3 path 6): deletion already refuses a non zero
    balance, and pockets live inside the balance, so every open pocket is empty
    here. Closes them in the caller's transaction (flush only). A pocket that
    still holds money is left open and logged: deletion must not hide money."""
    now = now or datetime.now(UTC)
    closed = 0
    for pocket in (
        db.query(SavingsPocket)
        .filter(SavingsPocket.user_id == user_id, SavingsPocket.status == PocketStatus.open.value)
        .with_for_update()
        .all()
    ):
        if Decimal(pocket.balance) > 0:
            log.error("pocket_not_empty_at_deletion user={} pocket={}", user_id, pocket.id)
            continue
        pocket.status = PocketStatus.closed.value
        pocket.closed_at = now
        closed += 1
    db.flush()
    return closed
