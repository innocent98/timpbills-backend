# mypy: disable-error-code="arg-type,assignment,misc"
# (legacy untyped Column models: every attribute reads as Column[...] without a plugin)
"""Route a fetched Anchor book transfer: our outbox row, a Master credit, or a drift alert.

Shared by the ``book.transfer.*`` webhook handler and the ops script
``scripts/apply_anchor_book_transfer.py`` so both make the same decision (L11,
L12). Money never moves here directly: matched rows go through
``AnchorMoneyService.settle`` (or the late-debit core when a purchase debit row
was already marked failed), unmatched ones through ``apply_external_credit``.

L12 is strict: only a COMPLETED transfer whose source is our Master and whose
destination is an ACTIVE Anchor account of ours is ever credited. Never logs
Anchor bodies, account numbers or PII (ids and kobo only).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import BookDirection, BookPurpose, BookStatus
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.wallet_credit_key import WalletCreditKey
from app.integrations.anchor.schemas import TransferResult
from app.services.anchor_master import get_master_account_id
from app.services.anchor_money_service import (
    AnchorMoneyService,
    BookRaceLost,
    SettleOutcome,
    split_reference,
)


class BookAction(str, enum.Enum):
    settle_row = "settle_row"  # one of our outbox rows, still open
    late_purchase_debit = "late_purchase_debit"  # purchase debit row already failed
    row_closed = "row_closed"  # one of our outbox rows, already finished
    external_credit = "external_credit"  # Master -> active user account, not ours
    already_applied = "already_applied"
    not_completed = "not_completed"
    refuse_not_master_source = "refuse_not_master_source"
    refuse_mismatch = "refuse_mismatch"  # matched our reference but not our movement
    reversed_on_closed = "reversed_on_closed"
    refuse_unknown_account = "refuse_unknown_account"
    refuse_inactive_account = "refuse_inactive_account"
    ignore = "ignore"  # touches none of our accounts


@dataclass(frozen=True)
class BookPlan:
    action: BookAction
    direction: str  # master_to_user | user_to_master | user_to_user | other
    amount_kobo: int
    matched: bool
    row: AnchorBookTransfer | None = None


def base_reference(reference: str) -> str:
    return split_reference(reference)[0]


def find_outbox_row(db: Session, transfer: TransferResult) -> AnchorBookTransfer | None:
    return (
        db.query(AnchorBookTransfer)
        .filter(
            (AnchorBookTransfer.anchor_transfer_id == transfer.id)
            | (AnchorBookTransfer.base_reference == base_reference(transfer.reference))
        )
        .first()
    )


def _accounts_by_deposit(db: Session, *ids: str | None) -> dict[str, AnchorAccount]:
    wanted = [i for i in ids if i]
    if not wanted:
        return {}
    rows = db.query(AnchorAccount).filter(AnchorAccount.deposit_account_id.in_(wanted)).all()
    return {a.deposit_account_id: a for a in rows}


def _matches_row(
    db: Session, row: AnchorBookTransfer, transfer: TransferResult, master_id: str
) -> bool:
    """A transfer found by reference is ours only if it is the same movement:
    a BOOK transfer, the row's amount, user deposit -> Master for a debit and
    Master -> user deposit for a credit, and not a different transfer id than
    the one a finished row already recorded (a collision or a double send)."""
    user_dep = (
        db.query(AnchorAccount.deposit_account_id)
        .filter(AnchorAccount.user_id == row.user_id)
        .scalar()
    )
    if row.direction == BookDirection.transfer:
        # L11b: exactly (sender deposit, recipient deposit), nothing else.
        recipient_dep = (
            db.query(AnchorAccount.deposit_account_id)
            .filter(AnchorAccount.user_id == row.counterparty_user_id)
            .scalar()
        )
        if recipient_dep is None or recipient_dep == user_dep:
            return False
        parties = (user_dep, recipient_dep)
    elif row.direction == BookDirection.debit:
        parties = (user_dep, master_id)
    else:
        parties = (master_id, user_dep)
    if (transfer.source_account_id, transfer.destination_account_id) != parties:
        return False
    if user_dep is None or transfer.kind != "BOOK" or transfer.amount_kobo != row.amount_kobo:
        return False
    open_row = row.status in (BookStatus.queued, BookStatus.sending)
    return open_row or row.anchor_transfer_id in (None, transfer.id)


async def plan_book_transfer(
    db: Session, client: Any, redis: Any, transfer: TransferResult
) -> BookPlan:
    """Decide what to do with a fetched transfer. Reads only."""
    master_id = await get_master_account_id(client, redis)
    src, dst = transfer.source_account_id, transfer.destination_account_id
    ours = _accounts_by_deposit(db, src, dst)
    if src == master_id and dst in ours:
        direction = "master_to_user"
    elif dst == master_id and src in ours:
        direction = "user_to_master"
    elif src in ours and dst in ours:
        direction = "user_to_user"
    else:
        direction = "other"

    def plan(action: BookAction, row: AnchorBookTransfer | None = None) -> BookPlan:
        return BookPlan(action, direction, transfer.amount_kobo, row is not None, row)

    row = find_outbox_row(db, transfer)
    if row is not None:
        if not _matches_row(db, row, transfer, master_id):
            return plan(BookAction.refuse_mismatch, row)
        if row.status in (BookStatus.queued, BookStatus.sending):
            return plan(BookAction.settle_row, row)
        if transfer.status == "REVERSED" and row.status in (
            BookStatus.completed,
            BookStatus.late_completed,
        ):
            return plan(BookAction.reversed_on_closed, row)
        if (
            row.status == BookStatus.failed
            and row.direction == BookDirection.debit
            and row.purpose == BookPurpose.purchase
            and transfer.status == "COMPLETED"
        ):
            return plan(BookAction.late_purchase_debit, row)
        return plan(BookAction.row_closed, row)
    if transfer.status != "COMPLETED":
        return plan(BookAction.not_completed)
    if src != master_id:
        if src in ours or dst in ours:
            return plan(BookAction.refuse_not_master_source)
        return plan(BookAction.ignore)
    acct = ours.get(dst) if dst else None
    if acct is None:
        return plan(BookAction.refuse_unknown_account)
    if acct.status != AnchorAccountStatus.active:
        return plan(BookAction.refuse_inactive_account)
    if (
        db.query(WalletCreditKey.id)
        .filter(WalletCreditKey.key == f"anchor_bk:{transfer.id}")
        .first()
        is not None
    ):
        return plan(BookAction.already_applied)
    return plan(BookAction.external_credit)


async def apply_planned(
    db: Session, svc: AnchorMoneyService, transfer: TransferResult, plan: BookPlan
) -> SettleOutcome:
    """Carry out a plan. Refusals never move money; ones that touch our
    accounts raise the ``anchor_book_unmatched`` ERROR for ops."""
    action, row = plan.action, plan.row
    if action is BookAction.settle_row:
        assert row is not None
        return await svc.settle(row.id)
    if action is BookAction.late_purchase_debit:
        assert row is not None
        return _late_purchase_debit(db, svc, row, transfer)
    if action is BookAction.refuse_mismatch:
        log.error(
            "anchor_book_unmatched transfer=%s direction=%s kobo=%s reason=reference_collision",
            transfer.id,
            plan.direction,
            transfer.amount_kobo,
        )
        return SettleOutcome.unknown_account
    if action is BookAction.reversed_on_closed:
        log.error("anchor_book_reversed transfer=%s kobo=%s", transfer.id, transfer.amount_kobo)
        return SettleOutcome.not_completed
    if action is BookAction.row_closed or action is BookAction.already_applied:
        return SettleOutcome.already_applied
    if action is BookAction.not_completed:
        return SettleOutcome.not_completed
    if action is BookAction.external_credit:
        return await svc.apply_external_credit(transfer)
    if action is BookAction.ignore:
        log.info("anchor_book_ignored transfer=%s kobo=%s", transfer.id, transfer.amount_kobo)
        return SettleOutcome.unknown_account
    log.error(
        "anchor_book_unmatched transfer=%s direction=%s kobo=%s reason=%s",
        transfer.id,
        plan.direction,
        transfer.amount_kobo,
        action.value,
    )
    if action is BookAction.refuse_not_master_source:
        return SettleOutcome.not_master_source
    return SettleOutcome.unknown_account


def _late_purchase_debit(
    db: Session, svc: AnchorMoneyService, row: AnchorBookTransfer, transfer: TransferResult
) -> SettleOutcome:
    """A purchase debit row the sweep already failed turns out COMPLETED: take
    the late-debit path (mirror debit keyed on the transfer, refund staged once)."""
    attempt = split_reference(transfer.reference)[1] or row.last_attempt or 1
    result = transfer.model_copy(update={"attempt": attempt})
    row_id, tx_id = row.id, row.transaction_id
    for _ in range(2):
        try:
            return svc.complete_late_purchase_debit(row_id, tx_id, result)
        except (BookRaceLost, IntegrityError):
            db.rollback()
    return SettleOutcome.pending


REVISIT_WINDOW = timedelta(hours=24)
REVISIT_EVERY = timedelta(minutes=10)


async def revisit_failed_purchase_debit(
    db: Session, svc: AnchorMoneyService, client: Any, redis: Any, row_id: Any, now: datetime
) -> SettleOutcome | None:
    """M4: a purchase debit finished ``failed`` as absent can still COMPLETE at
    Anchor later. Look it up by its own reference (at most every 10 minutes per
    row, tracked in ``next_attempt_at``) and, if COMPLETED and the parties and
    amount match, book it late. Returns None when nothing was found."""
    row = db.get(AnchorBookTransfer, row_id)
    if (
        row is None
        or row.status != BookStatus.failed
        or row.direction != BookDirection.debit
        or row.purpose != BookPurpose.purchase
    ):
        return None
    row.next_attempt_at = now + REVISIT_EVERY
    attempt = row.last_attempt or 1
    reference = f"{row.base_reference}-a{attempt}"
    db.commit()
    transfer = await client.get_transfer_by_reference(reference)
    if transfer is None or transfer.status != "COMPLETED":
        return None
    transfer = transfer.model_copy(update={"attempt": attempt})
    plan = await plan_book_transfer(db, client, redis, transfer)
    return await apply_planned(db, svc, transfer, plan)
