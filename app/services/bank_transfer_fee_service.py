"""Bank transfer fee, free daily count and stamp duty (L6, L7, N1, N2).

* Free count = the user's ``bank_transfer`` rows since Lagos midnight in
  ``pending`` / ``processing`` / ``success`` (a failed or returned transfer
  gives the slot back). Timpbills to Timpbills sends are P2P or book routed
  and never ``bank_transfer`` rows, so they never use a slot (N1).
* The fee is the app setting ``anchor_bank_fee_naira`` (default 10) from the
  transfer after ``anchor_bank_free_per_day`` (default 3).
* Stamp duty is a fixed 50 naira from 10,000 naira. The app setting
  ``anchor_nip_stamp_duty_mode`` says who moves it: ``we_collect`` (the
  default) debits the sender into Master, because Anchor takes the duty from
  our account; ``anchor_deducts`` only records it, for when Anchor takes it
  from the sender's account itself; ``none`` charges nothing.

Callers compute the quote inside the sender's money lock; nothing here moves
money, and nothing here is logged.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.services.app_setting_service import AppSettingService
from app.services.outbound_limit_service import OutboundLimitService

FREE_PER_DAY_KEY = "anchor_bank_free_per_day"
FEE_NAIRA_KEY = "anchor_bank_fee_naira"
DUTY_MODE_KEY = "anchor_nip_stamp_duty_mode"
DUTY_ANCHOR_DEDUCTS = "anchor_deducts"
DUTY_WE_COLLECT = "we_collect"
DUTY_NONE = "none"

DEFAULT_FREE_PER_DAY = 3
DEFAULT_FEE = Decimal("10.00")
STAMP_DUTY = Decimal("50.00")
STAMP_DUTY_THRESHOLD = Decimal("10000.00")

FREE_COUNTED_STATUSES = (
    TransactionStatus.pending,
    TransactionStatus.processing,
    TransactionStatus.success,
)
_ZERO = Decimal("0.00")


def _plain(value: Decimal) -> str:
    return format(Decimal(value).quantize(Decimal("0.01")), "f")


@dataclass(frozen=True)
class Quote:
    """What one transfer costs right now. ``free_left_today`` is the number of
    free slots left BEFORE this transfer."""

    amount: Decimal
    fee: Decimal
    stamp_duty: Decimal
    free_left_today: int
    daily_remaining: Decimal

    @property
    def total(self) -> Decimal:
        return self.amount + self.fee + self.stamp_duty

    def as_preview(self) -> dict:
        return {
            "amount": _plain(self.amount),
            "fee": _plain(self.fee),
            "stamp_duty": _plain(self.stamp_duty),
            "total": _plain(self.total),
            "free_transfers_left_today": self.free_left_today,
            "daily_remaining": _plain(self.daily_remaining),
        }


class BankTransferFeeService:
    def __init__(self, db: Session, *, now: Callable[[], datetime] | None = None) -> None:
        self._db = db
        self._now = now or (lambda: datetime.now(UTC))
        self._settings = AppSettingService(db=db)
        self._limits = OutboundLimitService(db, now=self._now)

    # settings ----------------------------------------------------------

    def _free_per_day(self) -> int:
        try:
            value = self._settings.get_int(FREE_PER_DAY_KEY, default=DEFAULT_FREE_PER_DAY)
        except (ValueError, TypeError):
            return DEFAULT_FREE_PER_DAY
        return value if value >= 0 else DEFAULT_FREE_PER_DAY

    def _fee_amount(self) -> Decimal:
        try:
            value = self._settings.get_decimal(FEE_NAIRA_KEY, default=DEFAULT_FEE)
            value = Decimal(value).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError, TypeError, KeyError):
            return DEFAULT_FEE
        return value if value >= 0 else DEFAULT_FEE

    def _duty_mode(self) -> str:
        return self._settings.get_str(DUTY_MODE_KEY, default=DUTY_WE_COLLECT)

    def collects_duty(self) -> bool:
        return self._duty_mode() == DUTY_WE_COLLECT

    # public ------------------------------------------------------------

    def free_used_today(self, user_id) -> int:
        return int(
            self._db.query(func.count(Transaction.id))
            .filter(
                Transaction.user_id == user_id,
                Transaction.type == TransactionType.bank_transfer,
                Transaction.status.in_(FREE_COUNTED_STATUSES),
                Transaction.created_at >= self._limits.day_start(),
            )
            .scalar()
            or 0
        )

    def free_left_today(self, user: User) -> int:
        return max(self._free_per_day() - self.free_used_today(user.id), 0)

    def fee_for_next(self, user: User) -> Decimal:
        return _ZERO if self.free_left_today(user) > 0 else self._fee_amount()

    def stamp_duty(self, amount: Decimal) -> Decimal:
        if self._duty_mode() not in (DUTY_WE_COLLECT, DUTY_ANCHOR_DEDUCTS):
            return _ZERO
        return STAMP_DUTY if Decimal(amount) >= STAMP_DUTY_THRESHOLD else _ZERO

    def quote(self, user: User, amount: Decimal) -> Quote:
        amount = Decimal(amount).quantize(Decimal("0.01"))
        left = self.free_left_today(user)
        return Quote(
            amount=amount,
            fee=_ZERO if left > 0 else self._fee_amount(),
            stamp_duty=self.stamp_duty(amount),
            free_left_today=left,
            daily_remaining=self._limits.remaining_today(user),
        )
