"""Keep the Anchor deposit account's freeze in line with the user's access state
(AML plan Task 5b).

One idempotent step, ``converge``, called after every access change commits
and again by the daily reconcile:

- suspended or closed: the account must be frozen at Anchor. A freeze stops
  money out (``ACCOUNT_FROZEN``) and bounces money in back to the sender
  (``ACCOUNT_FROZEN_DESTINATION``). We record ``compliance_frozen_at``.
- any other state: we unfreeze ONLY an account we froze ourselves
  (``compliance_frozen_at`` set). A freeze placed by Anchor, by the dashboard or
  by account deletion is never lifted here.
- we claim a freeze only when OUR call froze it (Anchor answers "already
  frozen" atomically), so a freeze someone else placed first is never claimed,
  and a later reactivation cannot lift it; ops is told.
- before lifting, we read the description back from Anchor and lift only an
  ``aml_*`` freeze (ours), in case ours was lifted and someone re-froze it.

A failure never undoes or blocks the suspension: the user stays suspended
locally, the error is stored on the row and ops is alerted. Ids and enums only
in logs and alerts, never an Anchor response body or customer text.

The Anchor row is locked for the whole step (including the HTTP call), so two
steps for the same user run one after the other and the later one acts on the
latest state.
"""

from __future__ import annotations

import enum
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import UserAccessState
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import User

FREEZE_STATES = frozenset({UserAccessState.suspended, UserAccessState.closed})
# Anchor's FRAUD reason for these; OTHER for every other access reason.
FRAUD_REASON_CODES = frozenset({"fraud_suspected", "mule_activity"})


class FreezeOutcome(str, enum.Enum):
    frozen = "frozen"  # frozen (or still frozen) by us
    unfrozen = "unfrozen"  # we lifted our own freeze
    unchanged = "unchanged"  # nothing to do
    frozen_elsewhere = "frozen_elsewhere"  # already frozen, not by us: left alone
    no_account = "no_account"  # no deposit account at Anchor yet
    deletion_frozen = "deletion_frozen"  # frozen by account deletion: never touched
    failed = "failed"  # Anchor call failed; stored and alerted


def anchor_freeze_reason(reason_code: str | None) -> str:
    return "FRAUD" if reason_code in FRAUD_REASON_CODES else "OTHER"


def freeze_description(reason_code: str | None) -> str:
    """What we store at Anchor: the internal code only, never a note."""
    return f"aml_{reason_code or 'other'}"


def is_our_description(desc: str | None) -> bool:
    return isinstance(desc, str) and desc.startswith("aml_")


def ops_alert(kind: str, user_id: Any, detail: str = "") -> None:
    """ERROR log (Sentry) plus a best-effort ops email. Ids and enums only."""
    log.error("ops_alert kind=%s user_id=%s detail=%s", kind, user_id, detail)
    try:
        from app.workers.tasks.ops_tasks import send_ops_email  # noqa: PLC0415

        send_ops_email.delay(
            subject=f"[Timpbills ops] Anchor freeze: {kind}",
            body=(
                f"An Anchor account freeze needs attention.\n\n"
                f"kind: {kind}\nuser_id: {user_id}\ndetail: {detail}\n\n"
                f"Check the user's access page in the admin console."
            ),
        )
    except Exception as exc:  # noqa: BLE001 - the alert must never fail the caller
        log.warning("anchor freeze ops email not queued: %s", type(exc).__name__)


def _error_code(exc: Exception) -> str:
    return f"{type(exc).__name__}:{getattr(exc, 'status', '')}"[:64]


async def converge(db: Session, client: Any, user_id: UUID) -> FreezeOutcome:
    """Make Anchor's freeze match the user's access state. Commits; never raises
    for an Anchor failure (stores it and alerts instead)."""
    acct = (
        db.query(AnchorAccount)
        .filter(AnchorAccount.user_id == user_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    user = db.query(User).filter(User.id == user_id).populate_existing().first()
    if acct is None or user is None or not acct.deposit_account_id:
        db.commit()
        return FreezeOutcome.no_account
    if acct.status == AnchorAccountStatus.frozen:
        db.commit()
        return FreezeOutcome.deletion_frozen
    account_id = acct.deposit_account_id
    want_frozen = user.access_state in FREEZE_STATES
    try:
        if want_frozen:
            froze = await client.freeze_account(
                account_id,
                freeze_description(user.access_reason_code),
                freeze_reason=anchor_freeze_reason(user.access_reason_code),
            )
            acct.compliance_freeze_error = None
            if froze or acct.compliance_frozen_at is not None:
                # Ours: this call froze it, or we already hold it (a repeat).
                if acct.compliance_frozen_at is None:
                    acct.compliance_frozen_at = datetime.now(UTC)
                db.commit()
                return FreezeOutcome.frozen
            # Anchor said "already frozen" and we hold no claim. If the freeze
            # carries our description, an earlier call of ours froze it and its
            # response was lost (timeout, or a failed commit): claim it now, or a
            # reactivation could never lift it.
            _frozen, desc = await client.get_account_freeze(account_id)
            if is_our_description(desc):
                acct.compliance_frozen_at = datetime.now(UTC)
                db.commit()
                return FreezeOutcome.frozen
            # Someone else's freeze. The money is stopped either way, but we must
            # never lift it.
            db.commit()
            ops_alert(
                "anchor_frozen_elsewhere",
                user_id,
                "account already frozen at Anchor; not ours to lift later",
            )
            return FreezeOutcome.frozen_elsewhere
        if acct.compliance_frozen_at is not None and user.anonymized_at is not None:
            # Account deletion has run: its own freeze must stay. Deletion clears
            # our claim when it marks the row frozen.
            db.commit()
            return FreezeOutcome.deletion_frozen
        if acct.compliance_frozen_at is not None:
            frozen, desc = await client.get_account_freeze(account_id)
            if frozen and not is_our_description(desc):
                # Our freeze was lifted (e.g. in the dashboard) and someone froze
                # it again for their own reason: drop our claim, leave theirs.
                acct.compliance_frozen_at = None
                acct.compliance_freeze_error = None
                db.commit()
                ops_alert(
                    "anchor_frozen_elsewhere",
                    user_id,
                    "freeze at Anchor is no longer ours; left in place",
                )
                return FreezeOutcome.frozen_elsewhere
            if frozen:
                await client.unfreeze_account(account_id)
            acct.compliance_frozen_at = None
            acct.compliance_freeze_error = None
            db.commit()
            return FreezeOutcome.unfrozen
        if acct.compliance_freeze_error is not None:
            acct.compliance_freeze_error = None
        db.commit()
        return FreezeOutcome.unchanged
    except Exception as exc:  # noqa: BLE001 - stored, alerted, retried by reconcile
        db.rollback()
        code = _error_code(exc)
        try:
            db.query(AnchorAccount).filter(AnchorAccount.user_id == user_id).update(
                {"compliance_freeze_error": code}
            )
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        ops_alert(
            "anchor_freeze_failed" if want_frozen else "anchor_unfreeze_failed", user_id, code
        )
        return FreezeOutcome.failed


async def check(db: Session, client: Any, user_id: UUID) -> bool | None:
    """Compare Anchor's flag with what the access state wants. Alerts on a
    mismatch and changes nothing. Returns True when they agree, False on a
    mismatch, None when there is nothing to compare or Anchor could not answer."""
    acct = db.query(AnchorAccount).filter(AnchorAccount.user_id == user_id).first()
    user = db.get(User, user_id)
    if acct is None or user is None or not acct.deposit_account_id:
        return None
    try:
        frozen = await client.get_account_frozen(acct.deposit_account_id)
    except Exception as exc:  # noqa: BLE001
        log.warning("anchor freeze check failed user_id=%s err=%s", user_id, _error_code(exc))
        return None
    if acct.status == AnchorAccountStatus.frozen:
        want = True  # account deletion froze it
    elif user.access_state in FREEZE_STATES:
        want = True
    else:
        # Active or restricted: the account should take money in and out. A freeze
        # here is either our leftover (converge lifts it) or someone else's (ops
        # must decide); both are worth an alert.
        want = False
    if frozen == want:
        return True
    ops_alert(
        "anchor_freeze_mismatch",
        user_id,
        f"anchor_frozen={frozen} access_state={user.access_state.value}",
    )
    return False


def enqueue_sync(user_id: Any) -> None:
    """Queue a converge after an access change commits. Never raises: the state
    change already happened, and the daily reconcile repairs a missed sync."""
    try:
        from app.workers.tasks.anchor_freeze_tasks import sync_anchor_freeze  # noqa: PLC0415

        sync_anchor_freeze.delay(str(user_id))
    except Exception as exc:  # noqa: BLE001
        log.warning("anchor freeze sync not queued user_id=%s err=%s", user_id, type(exc).__name__)
