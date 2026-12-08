"""The bank-out switches (L1), read in one place.

Bank transfers out need ``ANCHOR_ENABLED``, the phase 4 kill switch
``anchor_money_out_enabled`` (default on) and the phase 6 app setting
``anchor_bank_out_enabled``, which defaults to FALSE when absent so production
stays dark for bank-out even after the Anchor rail is on for P2P. Off means
503 PAYMENTS_UNAVAILABLE.
"""

from sqlalchemy.orm import Session

from app.core.config import settings
from app.services.anchor_money_errors import PaymentsUnavailable
from app.services.anchor_money_service import _KILL_SWITCH
from app.services.app_setting_service import AppSettingService

BANK_OUT_SWITCH = "anchor_bank_out_enabled"


def guard_bank_out(db: Session, *, include_money_out: bool = True) -> None:
    """Raise PaymentsUnavailable unless bank-out is on. Lookups (bank list,
    resolve) pass ``include_money_out=False``: like the phase 5 lookup they keep
    working while the money-out kill switch is off."""
    if not settings.ANCHOR_ENABLED:
        raise PaymentsUnavailable("anchor disabled")
    flags = AppSettingService(db=db)
    if include_money_out and not flags.get_bool(_KILL_SWITCH, default=True):
        raise PaymentsUnavailable("anchor money out is disabled")
    if not flags.get_bool(BANK_OUT_SWITCH, default=False):
        raise PaymentsUnavailable("bank out is disabled")
