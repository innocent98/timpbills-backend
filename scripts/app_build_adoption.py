"""App build adoption: the go/no-go number before raising ``min_app_build_*``.

Read only. Run INSIDE the api container:

    docker compose exec -T api python scripts/app_build_adoption.py --target-build 11

Counts users active in the last 30 days (``users.last_seen_at``, written by the
auth gate at most once an hour) by platform and by build bucket:

  pre_r1        last build is NULL: the app sent no X-App-Version header, so it is
                a store build at or before 1.2.7+10 and cannot show an update screen.
  r1_plus       last build is at or above ``--target-build``.
  below_target  a build number was sent but it is under ``--target-build``.

Pre-R1 apps send no platform either, so they all land under ``unknown``.

The go/no-go line is GO when the share of active users that raising the minimum
would block (pre_r1 + below_target) is under ``--threshold-pct`` (default 5).
The other agreed path, 14 days after both stores carry R1, is a date, not a
count: check it by hand.

Output is ``key=value`` totals only. Never ids, names, emails or numbers.

Exit codes: 0 done, 2 bad arguments.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import case, func  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models.user import User  # noqa: E402

EXIT_OK = 0
EXIT_BAD_ARGS = 2

ACTIVE_WINDOW = timedelta(days=30)
PLATFORMS = ("ios", "android", "unknown")
BUCKETS = ("pre_r1", "r1_plus", "below_target")


def _counts(db: Session, target_build: int, now: datetime) -> dict[tuple[str, str], int]:
    platform = func.coalesce(User.last_seen_app_platform, "unknown")
    bucket = case(
        (User.last_seen_app_build.is_(None), "pre_r1"),
        (User.last_seen_app_build >= target_build, "r1_plus"),
        else_="below_target",
    )
    rows = (
        db.query(platform, bucket, func.count())
        .filter(
            User.last_seen_at >= now - ACTIVE_WINDOW,
            User.deleted_at.is_(None),
            User.is_active.is_(True),
        )
        .group_by(platform, bucket)
        .all()
    )
    return {(p, b): n for p, b, n in rows}


def run(
    db: Session,
    target_build: int,
    *,
    threshold_pct: float = 5.0,
    now: datetime | None = None,
    out: Callable[[str], None] = print,
) -> int:
    if target_build < 1:
        out("REFUSED: --target-build must be at least 1")
        return EXIT_BAD_ARGS
    if not 0 < threshold_pct <= 100:
        out("REFUSED: --threshold-pct must be above 0 and at most 100")
        return EXIT_BAD_ARGS

    now = now or datetime.now(UTC)
    counts = _counts(db, target_build, now)
    db.rollback()  # read only: end the transaction without a write

    totals = {b: sum(counts.get((p, b), 0) for p in PLATFORMS) for b in BUCKETS}
    active = sum(totals.values())
    blocked = totals["pre_r1"] + totals["below_target"]

    out("READ ONLY")
    out(f"target_build={target_build}")
    out(f"active_total={active}")
    for p in PLATFORMS:
        for b in BUCKETS:
            out(f"{p}_{b}={counts.get((p, b), 0)}")
    for b in BUCKETS:
        out(f"{b}_total={totals[b]}")
    out(f"blocked_total={blocked}")
    if active == 0:
        out("blocked_pct=n/a")
        out("go_no_go=NO-GO no_active_users (nothing recorded yet: has the release gone out?)")
        return EXIT_OK
    pct = blocked * 100 / active
    out(f"blocked_pct={pct:.1f}")
    verdict = "GO" if pct < threshold_pct else "NO-GO"
    cmp = "under" if verdict == "GO" else "not under"
    out(f"go_no_go={verdict} blocked {pct:.1f}% is {cmp} the {threshold_pct:g}% threshold")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--target-build", type=int, required=True, help="the build to raise to")
    parser.add_argument("--threshold-pct", type=float, default=5.0)
    args = parser.parse_args(argv)

    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        return run(db, args.target_build, threshold_pct=args.threshold_pct)
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
