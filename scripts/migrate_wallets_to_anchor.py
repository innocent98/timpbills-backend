"""Move every active Anchor user's wallet (and balance) to Anchor (phase 7, L15).

For each user whose Anchor account is active and whose wallet is still on
Paystack, ``WalletMigrationService.migrate`` flips the wallet to Anchor and,
when it holds money, stages one book transfer Master -> user (the phase 4
outbox sends it; a Celery worker must be running). Zero balances just flip.

Run INSIDE the api container, dry run first:

    docker compose exec -T api python scripts/migrate_wallets_to_anchor.py
    docker compose exec -T api python scripts/migrate_wallets_to_anchor.py --apply --batch 100

    --apply               write (default: dry run, nothing is written)
    --batch N             users per run (default 100)
    --user-id UUID        only this user (the id is never echoed)
    --max-total-kobo N    cap the batch's total balance; a user who would push
                          the batch over the cap waits for a later run

Safety:
* ``--apply`` REFUSES (exit 2) unless Master's available balance covers this
  batch's total, plus every migration still staged, plus a floor. The floor is
  the app setting ``anchor_migration_master_floor_kobo`` (default 5,000,000
  kobo = 50,000 naira): Master must keep that much after the batch for fees and
  other traffic. A batch with no money to move (all zero balances) needs no
  Master check. It also refuses while ``ANCHOR_ENABLED`` is off.
* Resumable and idempotent: one ``anchor_wallet_migrations`` row per user. A
  rerun only sees users not yet migrated; a user skipped for open Paystack
  work (a pending bill, card or DVA funding) is picked up by a later run.
* Output is counts and kobo totals only, one ``key=value`` per line. Never ids,
  names, phones or account numbers.

Exit codes: 0 done (or dry run), 2 refused.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import func  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.db.models._enums import MigrationStatus, WalletProvider  # noqa: E402
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus  # noqa: E402
from app.db.models.anchor_wallet_migration import AnchorWalletMigration  # noqa: E402
from app.db.models.wallet import Wallet  # noqa: E402
from app.integrations.anchor.errors import AnchorError  # noqa: E402
from app.services.anchor_master import get_master_account_id  # noqa: E402
from app.services.anchor_money_service import PaymentsUnavailable, _kobo  # noqa: E402
from app.services.app_setting_service import AppSettingService  # noqa: E402
from app.services.wallet_migration_service import (  # noqa: E402
    WalletMigrationService,
    expected_anchor_kobo,
    has_paystack_work_in_flight,
    migration_delta_kobo,
)

EXIT_OK = 0
EXIT_REFUSED = 2

FLOOR_SETTING = "anchor_migration_master_floor_kobo"
DEFAULT_FLOOR_KOBO = 5_000_000  # 50,000 naira


def _classify(
    db: Session, only_user: UUID | None
) -> tuple[dict[str, int], list[tuple[str, UUID, int]]]:
    """Counts over every user, and the eligible users as (sort key, id, kobo)."""
    counts = {
        "eligible": 0,
        "zero_balance": 0,
        "skipped_in_flight": 0,
        "skipped_not_active": 0,
        "already_done": 0,
        "needs_ops": 0,
        "eligible_total_kobo": 0,
    }
    # A ``retrying`` row is a user still being counted, not a finished one;
    # ``needs_ops`` users are skipped until ops reset the row.
    done_ids = {
        r[0]
        for r in db.query(AnchorWalletMigration.user_id).filter(
            AnchorWalletMigration.status.in_((MigrationStatus.staged, MigrationStatus.completed))
        )
    }
    ops_ids = {
        r[0]
        for r in db.query(AnchorWalletMigration.user_id).filter(
            AnchorWalletMigration.status == MigrationStatus.needs_ops
        )
    }
    counts["already_done"] = len(done_ids)
    counts["needs_ops"] = len(ops_ids)
    done_ids |= ops_ids
    active_ids = {
        r[0]
        for r in db.query(AnchorAccount.user_id).filter(
            AnchorAccount.status == AnchorAccountStatus.active
        )
    }
    wallets = {
        r[0]: (r[1], r[2]) for r in db.query(Wallet.user_id, Wallet.provider, Wallet.balance).all()
    }
    eligible: list[tuple[str, UUID, int]] = []

    def consider(uid: UUID, kobo: int) -> None:
        if uid in done_ids:
            return
        if has_paystack_work_in_flight(db, uid):
            counts["skipped_in_flight"] += 1
            return
        # The amount Master will send: mirror minus inbound credits Anchor
        # already holds (same pure function and query the migration uses).
        kobo = max(migration_delta_kobo(kobo, expected_anchor_kobo(db, uid)), 0)
        counts["eligible"] += 1
        counts["eligible_total_kobo"] += kobo
        if kobo <= 0:
            counts["zero_balance"] += 1
        eligible.append((str(uid), uid, max(kobo, 0)))

    for uid, (provider, balance) in wallets.items():
        if only_user is not None and uid != only_user:
            continue
        if provider != WalletProvider.paystack or uid in done_ids:
            continue
        if uid not in active_ids:
            counts["skipped_not_active"] += 1
            continue
        consider(uid, _kobo(balance))
    # An active account whose wallet was never created is a zero wallet.
    for uid in active_ids - set(wallets) - done_ids:
        if only_user is None or uid == only_user:
            consider(uid, 0)
    eligible.sort()
    return counts, eligible


def _pick_batch(
    eligible: list[tuple[str, UUID, int]], batch: int, max_total_kobo: int | None
) -> tuple[list[UUID], int, int]:
    chosen: list[UUID] = []
    total = 0
    over_cap = 0
    for _, uid, kobo in eligible:
        if len(chosen) >= batch:
            break
        if max_total_kobo is not None and total + kobo > max_total_kobo:
            over_cap += 1
            continue
        chosen.append(uid)
        total += kobo
    return chosen, total, over_cap


async def _master_available(client: Any, redis: Any) -> int | None:
    try:
        master_id = await get_master_account_id(client, redis)
        return int((await client.get_balance(master_id)).available_kobo)
    except (PaymentsUnavailable, AnchorError):
        return None


async def run(
    db: Session,
    client: Any,
    redis: Any,
    *,
    apply: bool,
    batch: int = 100,
    user_id: UUID | None = None,
    max_total_kobo: int | None = None,
    out: Callable[[str], None] = print,
) -> int:
    counts, eligible = _classify(db, user_id)
    chosen, batch_total, over_cap = _pick_batch(eligible, batch, max_total_kobo)
    outstanding = (
        db.query(func.coalesce(func.sum(AnchorWalletMigration.amount_kobo), 0))
        .filter(AnchorWalletMigration.status == MigrationStatus.staged)
        .scalar()
    )
    floor = AppSettingService(db=db).get_int(FLOOR_SETTING, default=DEFAULT_FLOOR_KOBO)
    available = await _master_available(client, redis)
    needed = batch_total + int(outstanding)
    db.rollback()  # the read transaction ends before any write

    out("APPLY" if apply else "DRY RUN")
    for key, value in counts.items():
        out(f"{key}={value}")
    out(f"batch_users={len(chosen)}")
    out(f"batch_total_kobo={batch_total}")
    out(f"over_max_total_users={over_cap}")
    out(f"staged_outstanding_kobo={int(outstanding)}")
    out(f"master_needed_kobo={needed}")
    out(f"master_floor_kobo={floor}")
    out(f"master_available_kobo={'unavailable' if available is None else available}")

    if not apply:
        return EXIT_OK
    if not settings.ANCHOR_ENABLED:
        out("REFUSED: ANCHOR_ENABLED is off")
        return EXIT_REFUSED
    if batch_total > 0 and (available is None or available < needed + floor):
        out("REFUSED: Master available is below the batch total plus staged plus floor")
        return EXIT_REFUSED

    svc = WalletMigrationService(db, client, redis)
    results: dict[str, int] = {}
    for uid in chosen:
        outcome = await svc.migrate(uid)
        results[outcome.value] = results.get(outcome.value, 0) + 1
    for key in sorted(results):
        out(f"result_{key}={results[key]}")
    return EXIT_OK


async def _main(args: argparse.Namespace) -> int:
    from redis.asyncio import Redis

    from app.db.session import SessionLocal
    from app.integrations.anchor.client import shutdown_http
    from app.integrations.anchor.factory import select_anchor_client

    redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    db = SessionLocal()
    try:
        return await run(
            db,
            select_anchor_client(),
            redis,
            apply=args.apply,
            batch=args.batch,
            user_id=args.user_id,
            max_total_kobo=args.max_total_kobo,
        )
    finally:
        db.close()
        await redis.aclose()
        await shutdown_http()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument("--batch", type=int, default=100)
    parser.add_argument("--user-id", type=UUID)
    parser.add_argument("--max-total-kobo", type=int)
    args = parser.parse_args(argv)
    if args.batch < 1:
        parser.error("--batch must be at least 1")
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
