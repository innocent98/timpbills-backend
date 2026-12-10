"""Nightly savings pockets ledger check (savings pockets plan 4.3 path 7, Task P5).

Three invariants, each checked in SQL across every user:

* ``total``: ``wallets.pockets_total`` equals the sum of that user's open pocket
  balances (every pocket write keeps it; a drift means a bug).
* ``entries``: each pocket's ``balance`` equals the sum of its entries
  (deposits in, every other kind out). Entries are append only, so they are the
  record the balance must match.
* ``above_balance``: ``pockets_total <= balance``. Every outbound path and the
  shortfall rule keep it; a breach means money set aside the account no longer
  holds.

Read only: nothing is corrected here. The nightly task
(``app/workers/tasks/pocket_tasks.py``) raises one ops alert per run that
names ids only: no amounts, no names, no pocket text. Amounts are in the
returned records and in the admin pockets view.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.db.models._enums import PocketEntryKind, PocketStatus
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.savings_pocket_entry import SavingsPocketEntry
from app.db.models.wallet import Wallet


@dataclass(frozen=True)
class Mismatch:
    kind: str  # total | entries | above_balance
    user_id: UUID
    pocket_id: UUID | None
    expected_kobo: int
    actual_kobo: int


def _kobo(value: object) -> int:
    return int(Decimal(value or 0) * 100)


def find_mismatches(db: Session) -> list[Mismatch]:
    out: list[Mismatch] = []

    open_sum = (
        db.query(
            SavingsPocket.user_id.label("user_id"),
            func.coalesce(func.sum(SavingsPocket.balance), 0).label("total"),
        )
        .filter(SavingsPocket.status == PocketStatus.open.value)
        .group_by(SavingsPocket.user_id)
        .subquery()
    )
    rows = (
        db.query(Wallet.user_id, Wallet.pockets_total, Wallet.balance, open_sum.c.total)
        .outerjoin(open_sum, open_sum.c.user_id == Wallet.user_id)
        .filter((Wallet.pockets_total != 0) | (open_sum.c.total.isnot(None)))
        .all()
    )
    for user_id, pockets_total, balance, total in rows:
        if Decimal(pockets_total or 0) != Decimal(total or 0):
            out.append(Mismatch("total", user_id, None, _kobo(total), _kobo(pockets_total)))
        if Decimal(pockets_total or 0) > Decimal(balance or 0):
            out.append(
                Mismatch("above_balance", user_id, None, _kobo(balance), _kobo(pockets_total))
            )

    signed = case(
        (SavingsPocketEntry.kind == PocketEntryKind.deposit.value, SavingsPocketEntry.amount),
        else_=-SavingsPocketEntry.amount,
    )
    ledger = (
        db.query(
            SavingsPocketEntry.pocket_id.label("pocket_id"),
            func.coalesce(func.sum(signed), 0).label("net"),
        )
        .group_by(SavingsPocketEntry.pocket_id)
        .subquery()
    )
    for pocket_id, user_id, balance, net in (
        db.query(SavingsPocket.id, SavingsPocket.user_id, SavingsPocket.balance, ledger.c.net)
        .outerjoin(ledger, ledger.c.pocket_id == SavingsPocket.id)
        .all()
    ):
        if Decimal(balance or 0) != Decimal(net or 0):
            out.append(Mismatch("entries", user_id, pocket_id, _kobo(net), _kobo(balance)))
    return out
