"""Ops tool: apply one confirmed Anchor book transfer to the wallet mirror.

Run INSIDE the api container so it uses the app's own DB, Redis and Anchor keys:

    docker compose -f docker-compose.prod.yml exec -T api \\
        python scripts/apply_anchor_book_transfer.py <anchor transfer id>            # dry run
    docker compose -f docker-compose.prod.yml exec -T api \\
        python scripts/apply_anchor_book_transfer.py <anchor transfer id> --apply    # writes

Default is a DRY RUN: nothing is written. It fetches the transfer from Anchor and
prints the direction, the amount in kobo, whether one of our outbox rows matches
it, and the action it would take. ``--apply`` runs that action.

L12 is strict: only a COMPLETED transfer from our Master into an ACTIVE Anchor
account of ours that we did not initiate is credited (a ``wallet_funding``
"Money received from Timpbills", keyed ``anchor_bk:<id>``, so a second run is a
no-op). Everything else, for example a transfer from a probe deposit account,
is REFUSED with the reason and exit code 2. Output never contains Anchor
bodies, names or full account numbers (ids are shortened to the last 4 chars).

Exit codes: 0 dry run, applied or already applied; 1 transfer not found;
2 refused; 3 an outbox row already matches; 4 race lost (run again);
5 --apply ran but the transfer was not applied (outcome printed).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable
from typing import Any

from app.services.anchor_book_events import BookAction, apply_planned, plan_book_transfer
from app.services.anchor_money_service import AnchorMoneyService, BookRaceLost

EXIT_OK = 0
EXIT_NOT_FOUND = 1
EXIT_REFUSED = 2
EXIT_MATCHED_ROW = 3
EXIT_RACE = 4
EXIT_NOT_APPLIED = 5

_REFUSALS = {
    BookAction.not_completed: "transfer is not COMPLETED",
    BookAction.refuse_not_master_source: "source is not our Master account",
    BookAction.refuse_unknown_account: "destination is not an Anchor account of ours",
    BookAction.refuse_inactive_account: "destination account is not active",
    BookAction.ignore: "transfer touches none of our accounts",
    BookAction.refuse_mismatch: "reference matches one of our rows but not its parties or amount",
    BookAction.reversed_on_closed: "transfer was REVERSED after our row completed (ops must review)",
}
_MATCHED_ROW = {
    BookAction.settle_row: "the sweep or webhook will settle our outbox row; nothing written here",
    BookAction.late_purchase_debit: (
        "the webhook or revisit sweep will book the late debit; nothing written here"
    ),
    BookAction.row_closed: "our outbox row is already finished; nothing written here",
}
_DESCRIPTIONS = {
    BookAction.already_applied: "none, already applied",
    BookAction.external_credit: "credit the user's wallet (Money received from Timpbills)",
}


def _short(account_id: str | None) -> str:
    return f"...{account_id[-4:]}" if account_id else "none"


async def run(
    db: Any,
    client: Any,
    redis: Any,
    transfer_id: str,
    *,
    apply: bool,
    out: Callable[[str], None] = print,
) -> int:
    transfer = await client.get_transfer(transfer_id)
    if transfer is None:
        out(f"transfer {transfer_id}: not found at Anchor")
        return EXIT_NOT_FOUND
    plan = await plan_book_transfer(db, client, redis, transfer)
    refusal = _REFUSALS.get(plan.action)
    out(f"transfer: {transfer.id}")
    out(f"status: {transfer.status}")
    out(f"direction: {plan.direction}")
    out(f"amount_kobo: {plan.amount_kobo}")
    out(f"source: {_short(transfer.source_account_id)}")
    out(f"destination: {_short(transfer.destination_account_id)}")
    out(f"matched_outbox_row: {'yes' if plan.matched else 'no'}")
    if refusal is not None:
        out(f"REFUSED: {refusal}")
        return EXIT_REFUSED
    if plan.action in _MATCHED_ROW:
        out(f"action: {_MATCHED_ROW[plan.action]}")
        return EXIT_MATCHED_ROW
    out(f"action: {_DESCRIPTIONS[plan.action]}")
    if not apply:
        out("dry run: nothing written (use --apply to write)")
        return EXIT_OK
    if plan.action is BookAction.already_applied:
        out("applied: nothing to do")
        return EXIT_OK
    try:
        outcome = await apply_planned(db, AnchorMoneyService(db, client, redis), transfer, plan)
    except BookRaceLost:
        db.rollback()
        out("race lost: another writer applied this transfer, run again to confirm")
        return EXIT_RACE
    out(f"applied: {outcome.value}")
    if outcome.value in ("completed", "already_applied"):
        return EXIT_OK
    return EXIT_NOT_APPLIED


async def _main(transfer_id: str, apply: bool) -> int:
    from redis.asyncio import Redis

    from app.core.config import settings
    from app.db.session import SessionLocal
    from app.integrations.anchor.client import shutdown_http
    from app.integrations.anchor.factory import select_anchor_client

    redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    db = SessionLocal()
    try:
        return await run(db, select_anchor_client(), redis, transfer_id, apply=apply)
    finally:
        db.close()
        await redis.aclose()
        await shutdown_http()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("transfer_id", help="Anchor transfer id, e.g. 1796...-anc_trsf")
    parser.add_argument("--apply", action="store_true", help="write (default is a dry run)")
    args = parser.parse_args(argv)
    return asyncio.run(_main(args.transfer_id, args.apply))


if __name__ == "__main__":
    sys.exit(main())
