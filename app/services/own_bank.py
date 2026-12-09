"""Which bank our own Anchor accounts live at.

A typed (bank code, account number) may be one of our accounts in two ways:
the code is ``ANCHOR_OWN_BANK_CODE`` (the bank Anchor issues our accounts at in
this environment), or one of our account rows holds that number under that very
code (``AnchorAccount.bank_code``, written from Anchor when the account opened).
The second check means a wrong or changed setting cannot reopen the hole for
accounts Anchor already issued: they still route free and are never sent over
NIP. Used by the resolve route and the NIP send guard.
"""

from sqlalchemy.orm import Session

from app.core.config import FAKE_ELIGIBLE_ENVS, settings
from app.db.models.anchor_account import AnchorAccount

# The fake Anchor client issues Providus numbers. Dev and test only: outside
# them the setting is required (Settings refuses to boot without it).
FAKE_ANCHOR_BANK_CODE = "000023"


class OwnBankCodeMissing(RuntimeError):
    """ANCHOR_OWN_BANK_CODE is unset outside dev/test (boot normally refuses)."""


def own_bank_code() -> str:
    code = (settings.ANCHOR_OWN_BANK_CODE or "").strip()
    if code:
        return code
    if settings.ENVIRONMENT.strip().lower() in FAKE_ELIGIBLE_ENVS:
        return FAKE_ANCHOR_BANK_CODE
    raise OwnBankCodeMissing("ANCHOR_OWN_BANK_CODE is not set")


def is_own_bank_account(db: Session, bank_code: str, account_number: str) -> bool:
    if bank_code == own_bank_code():
        return True
    return (
        db.query(AnchorAccount.id)
        .filter(
            AnchorAccount.account_number == account_number,
            AnchorAccount.bank_code == bank_code,
        )
        .first()
        is not None
    )
