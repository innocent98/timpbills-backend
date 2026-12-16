"""Turn off every active Paystack dedicated account (DVA) at the window end (L16).

Run INSIDE the api container, dry run first:

    docker compose exec -T api python scripts/deactivate_paystack_dvas.py
    docker compose exec -T api python scripts/deactivate_paystack_dvas.py --apply --batch 50
    docker compose exec -T api python scripts/deactivate_paystack_dvas.py \\
        --user-id <user uuid> --apply          # one user only (staging probes)

    --apply        deactivate at Paystack and mark the row ``deactivated``
                   (default: dry run, nothing is called or written)
    --batch N      DVAs per run (default 100)
    --user-id UUID limit the run, the counts and the remaining total to that one
                   user's DVA (default: every user, as before)

Behaviour:
* Only ``active`` DVAs are touched. A DVA still pending (identity or assign) is
  counted, not touched.
* One DVA at a time: the Paystack call first, then the status change and a
  commit. A Paystack failure leaves that row ``active`` (counted ``failed``) and
  the run moves on; a rerun picks it up. A crash between the call and the commit
  is also safe to rerun.
* A credit that still arrives on a deactivated number is forwarded to the user's
  Anchor account as before (L11); nothing here changes that.
* The Paystack call (``DELETE /dedicated_account/{id}``) is an UNVERIFIED
  assumption (see ``PaystackClient.deactivate_dedicated_account``). Try it on a
  staging DVA before the production run.
* Output is ``key=value`` counts only. Never ids, account numbers or names.

Exit codes: 0 done (or dry run).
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

from sqlalchemy.orm import Session  # noqa: E402

from app.core.logger import log  # noqa: E402
from app.db.models._enums import VirtualAccountStatus  # noqa: E402
from app.db.models.virtual_account import VirtualAccount  # noqa: E402

EXIT_OK = 0

_PENDING = (VirtualAccountStatus.pending_identity, VirtualAccountStatus.pending_assign)


def _count(db: Session, *conds: Any) -> int:
    return db.query(VirtualAccount.id).filter(*conds).count()


async def run(
    db: Session,
    client: Any,
    *,
    apply: bool,
    batch: int = 100,
    user_id: UUID | None = None,
    out: Callable[[str], None] = print,
) -> int:
    active = VirtualAccount.status == VirtualAccountStatus.active
    # One user, or everyone. Every count and the apply query use the same scope.
    scope = [] if user_id is None else [VirtualAccount.user_id == user_id]
    counts = {
        "active": _count(db, active, *scope),
        "active_missing_paystack_id": _count(
            db, active, VirtualAccount.dedicated_account_id.is_(None), *scope
        ),
        "pending_untouched": _count(db, VirtualAccount.status.in_(_PENDING), *scope),
        "already_deactivated": _count(
            db, VirtualAccount.status == VirtualAccountStatus.deactivated, *scope
        ),
    }
    out("APPLY" if apply else "DRY RUN")
    if user_id is not None:
        out("scope=one_user")
    for key, value in counts.items():
        out(f"{key}={value}")
    if not apply:
        db.rollback()
        return EXIT_OK

    ids = [
        r[0]
        for r in db.query(VirtualAccount.id)
        .filter(active, VirtualAccount.dedicated_account_id.isnot(None), *scope)
        .order_by(VirtualAccount.created_at, VirtualAccount.id)
        .limit(batch)
    ]
    db.rollback()
    deactivated = failed = 0
    for row_id in ids:
        va = db.get(VirtualAccount, row_id)
        if va is None or va.status != VirtualAccountStatus.active or not va.dedicated_account_id:
            continue
        try:
            await client.deactivate_dedicated_account(dedicated_account_id=va.dedicated_account_id)
        except Exception as exc:  # noqa: BLE001 - counted by type, never printed
            log.warning("dva_deactivate_failed err=%s", type(exc).__name__)
            db.rollback()
            failed += 1
            continue
        va.status = VirtualAccountStatus.deactivated
        db.commit()
        deactivated += 1
    out(f"deactivated={deactivated}")
    out(f"failed={failed}")
    out(f"remaining_active={_count(db, active, *scope)}")
    return EXIT_OK


async def _main(args: argparse.Namespace) -> int:
    from app.db.session import SessionLocal
    from app.integrations.paystack.factory import select_paystack_client

    db = SessionLocal()
    try:
        return await run(
            db,
            select_paystack_client(),
            apply=args.apply,
            batch=args.batch,
            user_id=args.user_id,
        )
    finally:
        db.close()


def _parse_uuid(value: str) -> UUID:
    try:
        return UUID(value)
    except ValueError:
        raise argparse.ArgumentTypeError("use a user UUID") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument("--batch", type=int, default=100)
    parser.add_argument(
        "--user-id", type=_parse_uuid, help="limit the run to this one user (default: everyone)"
    )
    args = parser.parse_args(argv)
    if args.batch < 1:
        parser.error("--batch must be at least 1")
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
