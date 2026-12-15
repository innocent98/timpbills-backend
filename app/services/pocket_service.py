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

Holds and deposits: a deposit is capped by what the customer is shown
(balance minus the holds they were told about minus pockets) less money still
in flight to Anchor. A silent hold is not counted there, so a free, reversible
deposit cannot be used to measure it. Pocket money never leaves the account,
and every spend checks the true ``available_balance`` (holds and pockets both
subtracted), so a hold still stops exactly the held amount.

Free lock (2026-12-15): a pocket may carry an opt in lock until a date. While
locked, moving money back and deleting a pocket that holds money are refused
here, on the server, under the same pocket row lock the move takes, so a break,
a withdrawal and the lock date cannot interleave. Nothing about the lock costs
money; a forced shortfall move (``cover_shortfall``) is not a withdrawal and is
never blocked. With ``POCKETS_ENABLED`` off the lock is not enforced, so
switching the flag off never strands money (plan 9).

Pocket gaps (2026-12-15): the shortfall rule takes from unlocked pockets first and
reaches a locked pocket only as a last resort (so a forced debit never fails for
lack of funds), saying so on the ledger row and to the customer; a cancelled
break holds the next one back for 24 hours (``POCKET_BREAK_COOLDOWN``).

Pocket names are user text. They go in the transaction ``meta`` (History shows
"Saved to Rent") but never into logs or ops alerts; those carry ids and kobo.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import (
    POCKET_TX_TYPES,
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
from app.services import pocket_lock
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


_UNSET: Any = object()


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
    # The app's existing 402 code; pocket copy (a deposit is not a purchase).
    "INSUFFICIENT_BALANCE": (402, "Your balance is not enough to add this amount."),
    # Free lock: no fee, no penalty. Copy has no dashes and no interest words.
    "POCKET_LOCKED": (
        409,
        "This pocket is locked until {until}. The money is still yours. To use it sooner, "
        "break the lock and it will be ready 48 hours later, at no charge.",
    ),
    "POCKET_LOCK_BREAKING": (
        409,
        "You are breaking this lock. The money will be ready on {ready}. "
        "You can cancel the break until then.",
    ),
    "POCKET_LOCK_DATE_INVALID": (400, "Choose a lock date from the calendar."),
    "POCKET_LOCK_TOO_SOON": (400, "Choose a lock date at least 7 days from today."),
    "POCKET_LOCK_TOO_FAR": (400, "Choose a lock date within 24 months from today."),
    "POCKET_TARGET_DATE_INVALID": (400, "Choose a target date in the future, within 10 years."),
    "POCKET_ALREADY_LOCKED": (409, "This pocket is already locked."),
    "POCKET_NOT_LOCKED": (409, "This pocket is not locked."),
    "POCKET_BREAK_NOT_PENDING": (409, "There is no lock break to cancel."),
    "POCKET_BREAK_COOLDOWN": (
        409,
        "You cancelled a break on this pocket a short while ago. "
        "You can start a new one from {when}.",
    ),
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


def _lock_err(code: str, **fields: str) -> PocketError:
    status, message = ERRORS[code]
    return PocketError(code, status, message.format(**fields))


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
        # quantize raises InvalidOperation past the context precision (1e30).
        if not value.is_finite() or value <= 0 or value != value.quantize(_CENT):
            raise _err(code)
        return value.quantize(_CENT)
    except InvalidOperation:
        raise _err(code) from None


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


def clean_lock_until(raw: Any, now: datetime) -> date:
    """A lock day: 7 days to 24 months from today (Lagos)."""
    day = pocket_lock.parse_day(raw)
    if day is None:
        raise _err("POCKET_LOCK_DATE_INVALID")
    today = pocket_lock.today_lagos(now)
    if day < today + timedelta(days=pocket_lock.LOCK_MIN_DAYS):
        raise _err("POCKET_LOCK_TOO_SOON")
    if day > pocket_lock.add_months(today, pocket_lock.LOCK_MAX_MONTHS):
        raise _err("POCKET_LOCK_TOO_FAR")
    return day


def clean_target_date(raw: Any, now: datetime) -> date:
    """A display only target day: tomorrow or later, within 10 years."""
    day = pocket_lock.parse_day(raw)
    today = pocket_lock.today_lagos(now)
    if (
        day is None
        or day <= today
        or day > pocket_lock.add_months(today, 12 * pocket_lock.TARGET_DATE_MAX_YEARS)
    ):
        raise _err("POCKET_TARGET_DATE_INVALID")
    return day


def lock_state_of(pocket: SavingsPocket, now: datetime) -> pocket_lock.LockState:
    return pocket_lock.lock_state(pocket.lock_until, pocket.lock_break_effective_at, now)


def history_label(tx_type: TransactionType, meta: dict | None) -> str | None:
    """The History title of a pocket row (decision P15): "Saved to Rent" for
    money going in, "Moved from Rent" for every way it comes back (move back,
    delete, shortfall), and "Moved from Rent, lock lifted" when a shortfall had to
    take money from a locked pocket. ``None`` for any other type. The name is the one the
    pocket had at the time of the move, as kept in the row's ``meta``."""
    if tx_type not in POCKET_TX_TYPES:
        return None
    name = str((meta or {}).get("pocket_name") or "").strip() or "your pocket"
    if tx_type == TransactionType.pocket_deposit:
        return f"Saved to {name}"
    if (meta or {}).get("lock_lifted"):
        # A forced shortfall that had to reach a locked pocket says so in the
        # customer's History (pocket gaps, 2026-12-15).
        return f"Moved from {name}, lock lifted"
    return f"Moved from {name}"


# ── after commit notices ─────────────────────────────────────────────────────

_AFTER_COMMIT_KEY = "pocket_after_commit"
_HOOKED_KEY = "pocket_after_commit_hooked"
_SHORTFALL_KEY = "pocket_shortfall_pending"


def _drain(session: Session) -> None:
    session.info.pop(_SHORTFALL_KEY, None)
    for callback in session.info.pop(_AFTER_COMMIT_KEY, []):
        try:
            callback()
        except Exception as exc:  # noqa: BLE001 - a notice never undoes money
            log.warning("pocket after commit callback failed err=%s", type(exc).__name__)


def _discard(session: Session, *_args: Any) -> None:
    session.info.pop(_AFTER_COMMIT_KEY, None)
    session.info.pop(_SHORTFALL_KEY, None)


def _end(session: Session, transaction: Any) -> None:
    # Fires after ``after_commit`` (already drained) and also when a session
    # is closed without commit or rollback, which fires no ``after_rollback``:
    # a queued notice must never survive into the session's next transaction.
    if transaction.parent is None:
        _discard(session)


def after_commit(db: Session, callback: Callable[[], None]) -> None:
    """Run ``callback`` once the current transaction commits; drop it if the
    transaction rolls back or ends any other way (so a refused debit never
    sends a notice)."""
    if not db.info.get(_HOOKED_KEY):
        event.listen(db, "after_commit", _drain)
        event.listen(db, "after_rollback", _discard)
        event.listen(db, "after_transaction_end", _end)
        db.info[_HOOKED_KEY] = True
    db.info.setdefault(_AFTER_COMMIT_KEY, []).append(callback)


def _queue_shortfall_notice(
    db: Session, user_id: UUID, amount: Decimal, lifted: list[str] | None = None
) -> None:
    """One notice per user per transaction, with the amounts summed: a bank
    transfer debits the amount and the stamp duty separately, and each debit
    may run the shortfall rule. ``lifted`` names the locked pockets the money
    had to come from; when there are any, the notice says so (it replaces the
    plain one, so the customer still gets a single push)."""
    pending = db.info.setdefault(_SHORTFALL_KEY, {})
    holder = pending.get(user_id)
    if holder is None:
        holder = pending[user_id] = [_ZERO, []]

        def send() -> None:
            if holder[1]:
                _send_shortfall_lock_notice(user_id, holder[0], holder[1])
            else:
                _send_shortfall_notice(user_id, holder[0])

        after_commit(db, send)
    holder[0] += amount
    for name in lifted or []:
        if name not in holder[1]:
            holder[1].append(name)


def _send_shortfall_notice(user_id: UUID, amount: Decimal) -> None:
    from app.services.notification_service import (  # noqa: PLC0415
        NotificationEvent,
        _dispatch_safely,
    )

    # Push and inbox only (no email): neutral words, no reason.
    _dispatch_safely(
        user_id, None, NotificationEvent.pocket_shortfall, {"amount": _fmt_naira(amount)}
    )


def _join_names(names: list[str]) -> str:
    """ "Rent", "Rent and Car", "Rent, Car and Trip": user text, so only in the
    push and inbox copy, never in logs."""
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def _send_shortfall_lock_notice(user_id: UUID, amount: Decimal, names: list[str]) -> None:
    from app.services.notification_service import (  # noqa: PLC0415
        NotificationEvent,
        _dispatch_safely,
    )

    _dispatch_safely(
        user_id,
        None,
        NotificationEvent.pocket_shortfall_lock_lifted,
        {"amount": _fmt_naira(amount), "names": _join_names(names)},
    )


def _send_break_notice(user_id: UUID, name: str, ready: str) -> None:
    from app.services.notification_service import (  # noqa: PLC0415
        NotificationEvent,
        _dispatch_safely,
    )

    # Push and inbox: tells the owner, so a break they did not start is seen.
    _dispatch_safely(
        user_id,
        None,
        NotificationEvent.pocket_lock_break_started,
        {"name": name, "ready": ready},
    )


# ── the shortfall rule (decision P12) ────────────────────────────────────────


def _lock_rank(pocket: SavingsPocket, now: datetime) -> int:
    """How much a pocket's lock protects it from the shortfall rule: 0 not
    locked (or the flag is off, when no lock is enforced), 1 a break is running,
    2 locked. Lower is taken first."""
    if not settings.POCKETS_ENABLED:
        return 0
    state = lock_state_of(pocket, now)
    if state is pocket_lock.LockState.none:
        return 0
    return 1 if state is pocket_lock.LockState.breaking else 2


def _lock_lift_note(name: str) -> str:
    return (
        f"Moved from your locked {name} pocket to cover a balance correction. "
        "The lock is lifted for this amount."
    )


def cover_shortfall(
    db: Session, wallet: Wallet, *, cause: str | None, now: datetime | None = None
) -> Decimal:
    """Restore ``pockets_total <= balance`` after a debit we could not refuse.

    The caller holds ``wallet``'s row lock and commits. Takes the gap from open
    pockets, each with a ``shortfall`` entry and a ``pocket_withdrawal``
    transaction (``meta.reason = "balance_correction"``) flagged for ops. Queues
    one neutral notice to the user after commit. Returns the amount moved back
    to the balance.

    Order (pocket gaps, 2026-12-15): unlocked pockets first, the most recently
    created first; then, only if that is not enough, a pocket with a break
    running, then a locked one (newest first within each). A debit that cannot be
    refused must never be left uncovered, so the lock gives way as a last
    resort, and only for the amount taken: the rest of that pocket stays locked.
    The transaction row says so in plain words (``meta.lock_lifted`` and
    ``meta.note``) and the customer is told by name.

    ``cause`` is the ``ForcedDebit`` the caller named. It goes on each
    transaction (``meta.cause``), each ops flag and the ``ops_alert`` line, so
    every shortfall says which forced debit caused it.
    """
    cause = str(cause) if cause else "unknown"
    total = Decimal(wallet.pockets_total or 0)
    balance = Decimal(wallet.balance or 0)
    gap = total - balance
    if gap <= 0:
        return _ZERO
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
    # Rows are locked in the one row order (newest first), then ranked: the sort
    # is stable, so newest first holds inside each rank. The clock is read once
    # here, after the row locks, like every other lock decision.
    now = now or datetime.now(UTC)
    ranks = {p.id: _lock_rank(p, now) for p in pockets}
    pockets.sort(key=lambda p: ranks[p.id])
    txs = TransactionService(db=db)
    taken = _ZERO
    touched = 0
    lifted: list[str] = []
    for pocket in pockets:
        if taken >= gap:
            break
        take = min(Decimal(pocket.balance), gap - taken)
        pocket.balance = Decimal(pocket.balance) - take
        extra = {"reason": SHORTFALL_REASON, "cause": cause}
        if ranks[pocket.id] > 0:
            extra["lock_lifted"] = True
            extra["note"] = _lock_lift_note(pocket.name)
            lifted.append(pocket.name)
        tx = _record_move(
            db,
            txs,
            pocket,
            kind=PocketEntryKind.shortfall,
            tx_type=TransactionType.pocket_withdrawal,
            amount=take,
            key=None,
            extra_meta=extra,
        )
        flag_tx_for_ops(
            db,
            tx,
            OpsAlertKind.pocket_shortfall,
            detail=(
                f"user={wallet.user_id} pocket={pocket.id} cause={cause} "
                f"kobo={int(take * 100)}" + (" lock_lifted=1" if ranks[pocket.id] > 0 else "")
            ),
        )
        taken += take
        touched += 1
    wallet.pockets_total = total - taken
    if wallet.pockets_total > balance:
        # pockets_total was above the sum of open pockets: the ledger is out
        # of step. available_balance already floors at zero, so nothing more
        # can be spent; this line is the signal until the nightly ledger
        # check (plan Task P5) lands. Ids and kobo only.
        log.error(
            "pocket_shortfall_uncovered user=%s pockets_total_kobo=%s balance_kobo=%s",
            wallet.user_id,
            int(Decimal(wallet.pockets_total) * 100),
            int(balance * 100),
        )
    log.error(
        "ops_alert kind=pocket_shortfall cause=%s user=%s moved_kobo=%s pockets=%s locked_lifted=%s",
        cause,
        wallet.user_id,
        int(taken * 100),
        touched,
        len(lifted),
    )
    db.flush()
    if taken > 0:
        _queue_shortfall_notice(db, wallet.user_id, taken, lifted)
    return taken


def _release_total(db: Session, wallet: Wallet, amount: Decimal, tx: Transaction | None) -> None:
    """Lower ``pockets_total`` by money leaving a pocket. If the total is
    already below that pocket's balance the ledger has drifted (the total
    must equal the sum of open pockets): never clamp it quietly, because an
    understated total overstates ``available_balance``. Clamp at zero so the
    customer's money still comes back, and raise it to ops."""
    total = Decimal(wallet.pockets_total or 0)
    if total >= amount:
        wallet.pockets_total = total - amount
        return
    wallet.pockets_total = _ZERO
    log.error(
        "ops_alert kind=pocket_ledger_drift user=%s pockets_total_kobo=%s moved_kobo=%s",
        wallet.user_id,
        int(total * 100),
        int(amount * 100),
    )
    if tx is not None:
        flag_tx_for_ops(
            db,
            tx,
            OpsAlertKind.pocket_ledger_drift,
            detail=f"user={wallet.user_id} total_kobo={int(total * 100)}",
        )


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
        """The spendable figure a pocket answer carries: the one the customer
        is shown (``available_balance(shown=True)``), never one that a silent hold
        lowers."""
        return self._wallet.available_balance(user_id=user_id, shown=True)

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
        """Run ``work`` under the per user money lock. Any error inside rolls
        back the session so no row lock outlives the request."""
        from app.services.anchor_money_service import _LockBusy, _LockUnavailable  # noqa: PLC0415

        try:
            async with self._money.money_lock(user_id):
                try:
                    return work()
                except Exception:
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

    def create(
        self,
        user_id: UUID,
        *,
        name: Any,
        target_amount: Any,
        colour: Any,
        target_date: Any = None,
        lock_until: Any = None,
    ) -> SavingsPocket:
        self._require_enabled()
        self._require_user(user_id)
        limits = self.limits()
        clean = clean_name(name)
        target = clean_target(target_amount, limits)
        colour_value = clean_colour(colour)
        now = self._now()
        target_day = None if target_date is None else clean_target_date(target_date, now)
        lock_day = None if lock_until is None else clean_lock_until(lock_until, now)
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
            pocket = SavingsPocket(
                user_id=user_id,
                name=clean,
                target_amount=target,
                colour=colour_value,
                balance=_ZERO,
                status=PocketStatus.open.value,
                target_date=target_day,
                lock_until=lock_day,
            )
            self._db.add(pocket)
            self._db.commit()
        except Exception:
            # Never leave the wallet row lock held past the request.
            self._db.rollback()
            raise
        log.info("pocket_created user=%s pocket=%s", user_id, pocket.id)
        return pocket

    def update(
        self,
        user_id: UUID,
        pocket_id: UUID,
        *,
        name: Any = None,
        target_amount: Any = None,
        colour: Any = None,
        target_date: Any = _UNSET,
    ) -> SavingsPocket:
        """``target_date`` is the one field where ``None`` means clear it."""
        self._require_enabled()
        self._require_user(user_id)
        limits = self.limits()
        try:
            # The one lock order for pockets: wallet row, then pocket rows
            # (Opus lock-order review), even for an edit that moves no money.
            self._lock_wallet(user_id, anchor_only=False)
            pocket = self._lock_pocket(user_id, pocket_id)
            if name is not None:
                pocket.name = clean_name(name)
            if target_amount is not None:
                pocket.target_amount = clean_target(target_amount, limits)
            if colour is not None:
                pocket.colour = clean_colour(colour)
            if target_date is not _UNSET:
                pocket.target_date = (
                    None if target_date is None else clean_target_date(target_date, self._now())
                )
            self._mark_goal(pocket)
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        return pocket

    def _mark_goal(self, pocket: SavingsPocket) -> None:
        """Decision P7: set once, the first time the balance reaches the target."""
        if pocket.goal_reached_at is None and Decimal(pocket.balance) >= Decimal(
            pocket.target_amount
        ):
            pocket.goal_reached_at = self._now()

    # ── free lock ────────────────────────────────────────────────────────────

    def _refuse_if_locked(self, pocket: SavingsPocket) -> None:
        """Refuse a move of this pocket's money while it is locked. Called with
        the wallet and pocket row locks held, and reads the clock only now, so
        the answer is the state at the moment this request owns the row.

        With the flag off the lock is not enforced: switching pockets off must
        never strand money (plan 9)."""
        if not settings.POCKETS_ENABLED:
            return
        now = self._now()
        state = lock_state_of(pocket, now)
        if state is pocket_lock.LockState.locked:
            raise _lock_err("POCKET_LOCKED", until=pocket_lock.format_day(pocket.lock_until))
        if state is pocket_lock.LockState.breaking:
            raise _lock_err(
                "POCKET_LOCK_BREAKING",
                ready=pocket_lock.format_moment(pocket.lock_break_effective_at),
            )

    def _lock_edit(self, user_id: UUID, pocket_id: UUID, edit: Callable[[SavingsPocket], None]):
        """Run ``edit`` on the pocket under the wallet then pocket row locks (the
        one lock order) and commit. No money moves, so no money lock."""
        try:
            self._lock_wallet(user_id, anchor_only=False)
            pocket = self._lock_pocket(user_id, pocket_id)
            edit(pocket)
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        return pocket

    def set_lock(self, user_id: UUID, pocket_id: UUID, until: Any) -> SavingsPocket:
        """Lock a pocket until a day. Only an unlocked pocket (no lock, an
        ended lock, or a finished break) can be locked. Asking again for the
        lock it already has answers with it, so a retry after a lost reply is
        safe."""
        self._require_enabled()
        self._require_user(user_id)
        day = clean_lock_until(until, self._now())

        def edit(pocket: SavingsPocket) -> None:
            state = lock_state_of(pocket, self._now())
            if state is not pocket_lock.LockState.none:
                if state is pocket_lock.LockState.locked and pocket.lock_until == day:
                    return
                raise _err("POCKET_ALREADY_LOCKED")
            pocket.lock_until = day
            pocket.lock_break_requested_at = None
            pocket.lock_break_effective_at = None
            # A new lock is a new cycle: it gets its own "ready" push, and the
            # break cooldown of the old one is over (a new lock runs 7 days or more).
            pocket.lock_ready_notified_at = None
            pocket.lock_break_next_at = None

        pocket = self._lock_edit(user_id, pocket_id, edit)
        log.info("pocket_lock_set user=%s pocket=%s", user_id, pocket.id)
        return pocket

    def request_break(self, user_id: UUID, pocket_id: UUID) -> SavingsPocket:
        """Start breaking the lock: the money becomes movable 48 hours later (or
        when the lock ends, if that is sooner). Free. A second request while one
        is running changes nothing, so the clock can neither be extended nor
        shortened by repeating it; cancelling and asking again starts afresh."""
        self._require_user(user_id)
        started: list[datetime] = []

        def edit(pocket: SavingsPocket) -> None:
            now = self._now()
            state = lock_state_of(pocket, now)
            if state is pocket_lock.LockState.none:
                raise _err("POCKET_NOT_LOCKED")
            if state is pocket_lock.LockState.breaking:
                return
            # One break request per pocket per 24 hours, counted from the
            # request that was cancelled (stops a break, cancel, break loop that
            # would fire a notice each time). Only a cancel sets it.
            hold = pocket.lock_break_next_at
            if hold is not None and pocket_lock.aware(now) < pocket_lock.aware(hold):
                raise _lock_err("POCKET_BREAK_COOLDOWN", when=pocket_lock.format_moment(hold))
            pocket.lock_break_requested_at = now
            pocket.lock_break_effective_at = pocket_lock.break_ready_at(now, pocket.lock_until)
            started.append(pocket.lock_break_effective_at)
            name = pocket.name
            ready = pocket_lock.format_moment(pocket.lock_break_effective_at)
            after_commit(self._db, lambda: _send_break_notice(user_id, name, ready))

        pocket = self._lock_edit(user_id, pocket_id, edit)
        if started:
            log.info("pocket_lock_break_requested user=%s pocket=%s", user_id, pocket.id)
        return pocket

    def cancel_break(self, user_id: UUID, pocket_id: UUID) -> SavingsPocket:
        """Keep the lock: drop a break that has not finished yet."""
        self._require_user(user_id)

        def edit(pocket: SavingsPocket) -> None:
            if lock_state_of(pocket, self._now()) is not pocket_lock.LockState.breaking:
                raise _err("POCKET_BREAK_NOT_PENDING")
            asked = pocket.lock_break_requested_at
            if asked is not None:
                pocket.lock_break_next_at = pocket_lock.aware(asked) + pocket_lock.BREAK_COOLDOWN
            pocket.lock_break_requested_at = None
            pocket.lock_break_effective_at = None

        pocket = self._lock_edit(user_id, pocket_id, edit)
        log.info("pocket_lock_break_cancelled user=%s pocket=%s", user_id, pocket.id)
        return pocket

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

        def move() -> MoveResult:
            wallet = self._lock_wallet(user_id, anchor_only=True)
            pocket = self._lock_pocket(user_id, pocket_id)
            # The room is what the customer is shown (balance minus the holds
            # they were told about minus pockets), less anything already
            # promised to Anchor but not yet in the mirror. A silent hold is
            # left out on purpose: the deposit is free and reversible, so
            # refusing it at the silent hold would let a customer measure a
            # hold they must not learn of (AML N5). The hold is not weakened:
            # pocket money stays in the account, and every spend still checks
            # the true available_balance, which subtracts holds and pockets.
            room = self._wallet.available_balance(user_id=user_id, shown=True) - (
                self._money.in_flight_outbound_total(user_id)
            )
            if room < value:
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

        return await self._locked(
            user_id,
            lambda: self._once(
                lambda: self._replay(user_id, key, pocket_id, (PocketEntryKind.deposit,), value),
                move,
            ),
        )

    async def withdraw(
        self, user_id: UUID, pocket_id: UUID, amount: Any = None, *, key: str | None
    ) -> MoveResult:
        """Pocket -> balance; ``amount`` None means everything (decision P4).
        No PIN (P3) and allowed while the flag is off (rollback must never
        strand money; plan 9)."""
        self._require_user(user_id)
        value = None if amount is None else _money(amount, "POCKET_AMOUNT_INVALID")

        def move() -> MoveResult:
            wallet = self._lock_wallet(user_id, anchor_only=False)
            pocket = self._lock_pocket(user_id, pocket_id)
            held = Decimal(pocket.balance)
            take = held if value is None else value
            if take <= 0:
                raise _err("POCKET_EMPTY")
            if take > held:
                raise _err("POCKET_AMOUNT_ABOVE_BALANCE")
            self._refuse_if_locked(pocket)
            pocket.balance = held - take
            tx = _record_move(
                self._db,
                self._tx,
                pocket,
                kind=PocketEntryKind.withdrawal,
                tx_type=TransactionType.pocket_withdrawal,
                amount=take,
                key=key,
            )
            _release_total(self._db, wallet, take, tx)
            return self._commit_move(user_id, pocket, take, tx)

        return await self._locked(
            user_id,
            lambda: self._once(
                lambda: self._replay(user_id, key, pocket_id, (PocketEntryKind.withdrawal,), value),
                move,
            ),
        )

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
                self._refuse_if_locked(pocket)
                pocket.balance = _ZERO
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
                _release_total(self._db, wallet, held, tx)
            pocket.status = PocketStatus.closed.value
            pocket.closed_at = self._now()
            return self._commit_move(user_id, pocket, held, tx)

        return await self._locked(user_id, work)

    def _once(
        self, replay: Callable[[], MoveResult | None], move: Callable[[], MoveResult]
    ) -> MoveResult:
        """Replay a finished request, else move. The money lock keeps two
        requests with the same key apart, but it can expire (180 s) or Redis
        can be flushed: then the unique ``(user_id, idempotency_key)`` on the
        entries is the last guard, and it fires at the flush inside ``move``.
        The loser rolls back and answers as a replay of the winner."""
        found = replay()
        if found is not None:
            return found
        try:
            return move()
        except IntegrityError:
            self._db.rollback()
            found = replay()
            if found is not None:
                return found
            raise _err("TX_IN_FLIGHT") from None

    def _commit_move(
        self, user_id: UUID, pocket: SavingsPocket, moved: Decimal, tx: Transaction | None
    ) -> MoveResult:
        self._db.commit()
        return MoveResult(
            pocket=pocket,
            moved=moved,
            transaction=tx,
            available_balance=self.available_balance(user_id),
        )


def locked_pockets_with_money(
    db: Session, user_id: UUID, *, now: datetime | None = None
) -> list[SavingsPocket]:
    """Open pockets that still hold money and whose lock is in force (a lock or
    a break that is still running). Empty with the flag off: no lock is enforced
    then. Read only; the caller decides what to do (account deletion refuses)."""
    if not settings.POCKETS_ENABLED:
        return []
    now = now or datetime.now(UTC)
    rows = (
        db.query(SavingsPocket)
        .filter(
            SavingsPocket.user_id == user_id,
            SavingsPocket.status == PocketStatus.open.value,
            SavingsPocket.balance > 0,
            SavingsPocket.lock_until.isnot(None),
        )
        .order_by(SavingsPocket.lock_until.asc(), SavingsPocket.created_at.asc())
        .all()
    )
    return [p for p in rows if lock_state_of(p, now) is not pocket_lock.LockState.none]


def locked_pocket_deletion_message(
    pockets: list[SavingsPocket], now: datetime | None = None
) -> str:
    """Account deletion refused: name the locked pocket and say what to do. One
    pocket gets its lock day (or, if a break is running, when the money is
    ready); several are named together. No dashes, no fee or interest words."""
    now = now or datetime.now(UTC)
    move_out = "move your money out of your account before deleting it."
    if len(pockets) == 1:
        p = pockets[0]
        if lock_state_of(p, now) is pocket_lock.LockState.breaking:
            ready = pocket_lock.format_moment(p.lock_break_effective_at)
            return (
                f"Your {p.name} pocket still holds money. Its lock break will be done "
                f"on {ready}. After that, {move_out}"
            )
        return (
            f"Your {p.name} pocket is locked until {pocket_lock.format_day(p.lock_until)} "
            f"and still holds money. Break the lock (it takes 48 hours, at no charge) "
            f"or wait for the lock day, then {move_out}"
        )
    names = _join_names([p.name for p in pockets])
    return (
        f"Your {names} pockets are locked and still hold money. Break each lock "
        f"(it takes 48 hours, at no charge) or wait for the lock day, then {move_out}"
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
        # The same row order as cover_shortfall (Opus lock-order review).
        .order_by(SavingsPocket.created_at.desc(), SavingsPocket.id.desc())
        .with_for_update()
        .all()
    ):
        if Decimal(pocket.balance) > 0:
            log.error("pocket_not_empty_at_deletion user=%s pocket=%s", user_id, pocket.id)
            continue
        pocket.status = PocketStatus.closed.value
        pocket.closed_at = now
        closed += 1
    db.flush()
    return closed
