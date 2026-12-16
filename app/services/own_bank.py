"""Which bank our own Anchor accounts live at, and which rows a typed account is.

``ANCHOR_OWN_BANK_CODE`` is the bank Anchor issues our accounts at in this
environment (sandbox Providus, live 9PSB). A typed (bank code, account number)
is one of our accounts only when a row holds that number AT THAT BANK:

* a row with a stored ``bank_code`` (written from Anchor when the account
  opened) matches only that code, whatever the setting says. A wrong or changed
  setting therefore cannot pull someone else's account at another bank into the
  free route, nor let an issued account of ours leave over NIP;
* a row with no stored code is taken to be at the configured bank.

Status is ignored here on purpose: a frozen, pending or out-of-rollout account
is still ours and must never receive a paid NIP send. Reachability for the free
route is decided by the P2P service afterwards.
"""

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import FAKE_ELIGIBLE_ENVS, settings
from app.db.models.anchor_account import AnchorAccount

# The fake Anchor client issues Providus numbers. Used only while the fake
# client is the one that runs (dev/test env, and forced or no Anchor key).
FAKE_ANCHOR_BANK_CODE = "000023"


class OwnBankCodeMissing(RuntimeError):
    """ANCHOR_OWN_BANK_CODE is unset where the real Anchor client runs (boot
    normally refuses this; raised here so a send fails closed regardless)."""


def _fake_anchor_in_use() -> bool:
    env = settings.ENVIRONMENT.strip().lower()
    return env in FAKE_ELIGIBLE_ENVS and (
        bool(settings.FORCE_FAKE_PROVIDERS) or not settings.ANCHOR_API_KEY
    )


def own_bank_code() -> str:
    code = (settings.ANCHOR_OWN_BANK_CODE or "").strip()
    if code:
        return code
    if _fake_anchor_in_use():
        return FAKE_ANCHOR_BANK_CODE
    raise OwnBankCodeMissing("ANCHOR_OWN_BANK_CODE is not set")


def find_own_account(db: Session, bank_code: str, account_number: str) -> AnchorAccount | None:
    """Our account row for this number at this bank, any status, or None."""
    at_bank = AnchorAccount.bank_code == bank_code
    if bank_code == own_bank_code():
        at_bank = or_(at_bank, AnchorAccount.bank_code.is_(None))
    return (
        db.query(AnchorAccount)
        .filter(AnchorAccount.account_number == account_number, at_bank)
        .order_by(AnchorAccount.bank_code.is_(None))  # a stored-code row first
        .first()
    )
