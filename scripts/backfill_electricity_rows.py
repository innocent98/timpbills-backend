"""Backfill old electricity rows so the receipt page shows token and units.

Strips the stored ``"Token : "`` label and, with ``--requery``, asks VTPass (a
read, by request id) for rows that still have no token or no units. Dry run by
default; ``--apply`` writes. ``--dry-run`` is accepted as an explicit no-op.
Idempotent: a clean row is never touched and never requeried. Prints counts
only, never a token, reference or id.

    poetry run python scripts/backfill_electricity_rows.py                      # dry run
    poetry run python scripts/backfill_electricity_rows.py --apply              # strip labels
    poetry run python scripts/backfill_electricity_rows.py --apply --requery --limit 50
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


async def _run(args: argparse.Namespace) -> dict[str, int]:
    from app.db.session import SessionLocal
    from app.integrations.vtpass.factory import select_vtpass_client
    from app.services.electricity_backfill import backfill

    provider = select_vtpass_client() if args.requery else None
    with SessionLocal() as db:
        return await backfill(db, apply=args.apply, provider=provider, limit=args.limit)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    parser.add_argument("--dry-run", action="store_true", help="explicit dry run (the default)")
    parser.add_argument("--requery", action="store_true", help="ask VTPass for missing token/units")
    parser.add_argument("--limit", type=int, default=None, help="max requeries this run")
    args = parser.parse_args()
    if args.apply and args.dry_run:
        parser.error("--apply and --dry-run are mutually exclusive")
    counts = asyncio.run(_run(args))
    mode = "APPLIED" if args.apply else "DRY RUN"
    print(mode, " ".join(f"{k}={v}" for k, v in counts.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
