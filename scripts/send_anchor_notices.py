"""Send the phase 7 migration notices (L14, N8): push + email, once per user.

Run INSIDE the api container, dry run first:

    docker compose exec -T api python scripts/send_anchor_notices.py switch
    docker compose exec -T api python scripts/send_anchor_notices.py switch --apply
    docker compose exec -T api python scripts/send_anchor_notices.py dva_reminder \\
        --window-end 2027-01-12 --apply
    docker compose exec -T api python scripts/send_anchor_notices.py switch \\
        --user-id <user uuid> --apply          # one user only (staging probes)

Kinds:
  switch           ``anchor_bvn_needed`` to users with no BVN who hold a balance on
                   the Paystack rail or still have a live dedicated account (DVA).
                   Users with a BVN need nothing beyond the in-app banner.
  dva_reminder     ``dva_retiring_reminder`` to users with a live DVA, or a DVA
                   credit in the last 90 days, who have a new Anchor account number
                   to point to. Needs ``--window-end YYYY-MM-DD`` (the last day the
                   old numbers work).
  frozen_reminder  ``frozen_balance_reminder``, monthly: Paystack wallet, balance
                   above zero, still no BVN. Once per calendar month per user; it
                   stops by itself once the user verifies.
  moved_backfill   ``anchor_account_moved`` to completed migrations that were never
                   notified (``anchor_wallet_migrations.notified_at`` is null).

Safety:
* Dry run by default: counts only, nothing is written or sent. ``--apply`` sends.
* Once per user per kind is enforced in the database (``anchor_notice_sends``
  unique on user, kind, period; ``notified_at`` for moved_backfill). The row is
  claimed BEFORE the send, so a rerun, a second operator or a crash never
  duplicates a notice. If the enqueue fails the claim is released for next run.
* ``--batch N`` users per batch (default 200), ``--pause-seconds`` between batches.
* ``--user-id UUID`` limits the run to that one user: the same eligibility rules
  and the same once-per-user dedupe apply, so a user who is not eligible counts as
  ``eligible=0`` and nothing is sent. Without it the run covers everyone, as before.
* Output is ``key=value`` counts only. Never ids, names, emails or numbers.

Exit codes: 0 done (or dry run), 2 bad arguments.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.core.logger import log  # noqa: E402
from app.db.models._enums import (  # noqa: E402
    MigrationStatus,
    TransactionStatus,
    TransactionType,
    VirtualAccountStatus,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount  # noqa: E402
from app.db.models.anchor_notice_send import AnchorNoticeSend  # noqa: E402
from app.db.models.anchor_wallet_migration import AnchorWalletMigration  # noqa: E402
from app.db.models.transaction import Transaction  # noqa: E402
from app.db.models.user import User  # noqa: E402
from app.db.models.virtual_account import VirtualAccount  # noqa: E402
from app.db.models.wallet import Wallet  # noqa: E402
from app.services.notification_service import (  # noqa: E402
    NotificationEvent,
    build_bvn_needed_context,
    build_dva_retiring_context,
    build_frozen_reminder_context,
)
from app.services.wallet_migration_service import notify_account_moved  # noqa: E402

EXIT_OK = 0
EXIT_BAD_ARGS = 2

KINDS = ("switch", "dva_reminder", "frozen_reminder", "moved_backfill")
DVA_CREDIT_WINDOW = timedelta(days=90)

Send = Callable[..., None]


@dataclass(frozen=True)
class _Target:
    """One recipient, with everything the notice needs. Never printed."""

    user_id: UUID
    email: str
    context: dict[str, Any]


def _live_users():
    return (User.deleted_at.is_(None), User.is_active.is_(True))


def _default_send(**kwargs: Any) -> None:
    from app.workers.tasks.notification_tasks import dispatch_delay

    dispatch_delay(**kwargs)


def _period(kind: str, now: datetime) -> str:
    return f"{now:%Y-%m}" if kind == "frozen_reminder" else ""


def _already_sent_ids(db: Session, kind: str, period: str) -> set[UUID]:
    return {
        r[0]
        for r in db.query(AnchorNoticeSend.user_id).filter(
            AnchorNoticeSend.kind == kind, AnchorNoticeSend.period == period
        )
    }


def _dva_credit_user_ids(db: Session, now: datetime) -> set[UUID]:
    """Users whose DVA received money in the last 90 days. The channel lives in
    JSON ``meta``, so it is filtered here (the set is small: DVA credits only)."""
    rows = (
        db.query(Transaction.user_id, Transaction.meta)
        .filter(
            Transaction.type == TransactionType.wallet_funding,
            Transaction.status == TransactionStatus.success,
            Transaction.created_at >= now - DVA_CREDIT_WINDOW,
        )
        .all()
    )
    return {uid for uid, meta in rows if (meta or {}).get("funding_channel") == "dedicated_nuban"}


def _live_dva_user_ids(db: Session) -> set[UUID]:
    return {
        r[0]
        for r in db.query(VirtualAccount.user_id).filter(
            VirtualAccount.status == VirtualAccountStatus.active
        )
    }


def _paystack_wallets(db: Session) -> dict[UUID, Decimal]:
    return {
        uid: Decimal(balance)
        for uid, balance in db.query(Wallet.user_id, Wallet.balance).filter(
            Wallet.provider == WalletProvider.paystack
        )
    }


def _users_by_id(db: Session, ids: set[UUID], *, no_bvn: bool) -> dict[UUID, str]:
    """id -> email for live users in ``ids`` (optionally only those with no BVN)."""
    if not ids:
        return {}
    q = db.query(User.id, User.email).filter(User.id.in_(ids), *_live_users())
    if no_bvn:
        q = q.filter(User.bvn_bidx.is_(None))
    return dict(q.all())


def _targets_switch(db: Session, now: datetime, _args: Any) -> tuple[list[_Target], dict[str, int]]:
    wallets = _paystack_wallets(db)
    holders = {uid for uid, bal in wallets.items() if bal > 0}
    candidates = holders | _live_dva_user_ids(db)
    emails = _users_by_id(db, candidates, no_bvn=True)
    out = [
        _Target(
            uid,
            emails[uid],
            build_bvn_needed_context(amount=wallets.get(uid) if uid in holders else None),
        )
        for uid in sorted(emails, key=str)
    ]
    return out, {}


def _targets_frozen(db: Session, now: datetime, _args: Any) -> tuple[list[_Target], dict[str, int]]:
    wallets = {uid: bal for uid, bal in _paystack_wallets(db).items() if bal > 0}
    emails = _users_by_id(db, set(wallets), no_bvn=True)
    out = [
        _Target(uid, emails[uid], build_frozen_reminder_context(amount=wallets[uid]))
        for uid in sorted(emails, key=str)
    ]
    return out, {}


def _targets_dva(
    db: Session, now: datetime, args: Any
) -> tuple[list[_Target], dict[str, int]]:
    candidates = _live_dva_user_ids(db) | _dva_credit_user_ids(db, now)
    emails = _users_by_id(db, candidates, no_bvn=False)
    new_accounts = {
        uid: (bank, number)
        for uid, bank, number in db.query(
            AnchorAccount.user_id, AnchorAccount.bank_name, AnchorAccount.account_number
        ).filter(AnchorAccount.user_id.in_(set(emails)), AnchorAccount.account_number.isnot(None))
    }
    date_text = f"{args.window_end.day} {args.window_end:%B %Y}"
    out: list[_Target] = []
    skipped = 0
    for uid in sorted(emails, key=str):
        if uid not in new_accounts:
            skipped += 1  # no new number to point them to yet
            continue
        bank, number = new_accounts[uid]
        out.append(
            _Target(
                uid,
                emails[uid],
                build_dva_retiring_context(
                    date_text=date_text,
                    bank_name=(bank or "Providus Bank").title(),
                    account_number=number,
                ),
            )
        )
    return out, {"skipped_no_new_account": skipped}


_EVENTS = {
    "switch": NotificationEvent.anchor_bvn_needed,
    "dva_reminder": NotificationEvent.dva_retiring_reminder,
    "frozen_reminder": NotificationEvent.frozen_balance_reminder,
}
_TARGETS = {
    "switch": _targets_switch,
    "dva_reminder": _targets_dva,
    "frozen_reminder": _targets_frozen,
}


def _pause(batch_index: int, pause_seconds: float, sleep: Callable[[float], None]) -> None:
    if batch_index > 0 and pause_seconds > 0:
        sleep(pause_seconds)


def _run_moved_backfill(
    db: Session,
    *,
    apply: bool,
    batch: int,
    pause_seconds: float,
    user_id: UUID | None,
    sleep: Callable[[float], None],
    out: Callable[[str], None],
) -> int:
    query = db.query(AnchorWalletMigration.user_id).filter(
        AnchorWalletMigration.status == MigrationStatus.completed,
        AnchorWalletMigration.notified_at.is_(None),
    )
    if user_id is not None:
        query = query.filter(AnchorWalletMigration.user_id == user_id)
    pending = [
        r[0] for r in query.order_by(AnchorWalletMigration.created_at, AnchorWalletMigration.id)
    ]
    out("APPLY" if apply else "DRY RUN")
    out("kind=moved_backfill")
    if user_id is not None:
        out("scope=one_user")
    out(f"eligible={len(pending)}")
    if not apply:
        return EXIT_OK
    sent = failed = 0
    for i in range(0, len(pending), batch):
        _pause(i, pause_seconds, sleep)
        for uid in pending[i : i + batch]:
            try:
                ok = notify_account_moved(db, uid)
            except Exception as exc:  # noqa: BLE001 - counted, never printed
                db.rollback()
                log.warning("anchor_notices: moved send failed err=%s", type(exc).__name__)
                ok = False
            sent += 1 if ok else 0
            failed += 0 if ok else 1
    out(f"sent={sent}")
    out(f"not_sent={failed}")
    return EXIT_OK


def run(
    db: Session,
    kind: str,
    *,
    apply: bool = False,
    batch: int = 200,
    pause_seconds: float = 2.0,
    window_end: date | None = None,
    user_id: UUID | None = None,
    now: datetime | None = None,
    send: Send | None = None,
    sleep: Callable[[float], None] = time.sleep,
    out: Callable[[str], None] = print,
) -> int:
    if kind not in KINDS:
        out(f"REFUSED: unknown kind (expected one of {', '.join(KINDS)})")
        return EXIT_BAD_ARGS
    if kind == "dva_reminder" and window_end is None:
        out("REFUSED: dva_reminder needs --window-end YYYY-MM-DD")
        return EXIT_BAD_ARGS
    if kind == "moved_backfill":
        return _run_moved_backfill(
            db,
            apply=apply,
            batch=batch,
            pause_seconds=pause_seconds,
            user_id=user_id,
            sleep=sleep,
            out=out,
        )

    now = now or datetime.now(UTC)
    period = _period(kind, now)
    args = argparse.Namespace(window_end=window_end)
    targets, extra = _TARGETS[kind](db, now, args)
    if user_id is not None:
        targets = [t for t in targets if t.user_id == user_id]
    done = _already_sent_ids(db, kind, period)
    todo = [t for t in targets if t.user_id not in done]
    db.rollback()  # end the read transaction before any write

    out("APPLY" if apply else "DRY RUN")
    out(f"kind={kind}")
    if user_id is not None:
        out("scope=one_user")
    out(f"candidates={len(targets)}")
    out(f"already_sent={len(targets) - len(todo)}")
    out(f"eligible={len(todo)}")
    for key, value in extra.items():
        out(f"{key}={value}")
    if not apply:
        return EXIT_OK

    dispatch = send or _default_send
    event = _EVENTS[kind]
    sent = raced = failed = 0
    for i in range(0, len(todo), batch):
        _pause(i, pause_seconds, sleep)
        for t in todo[i : i + batch]:
            if _claim(db, t.user_id, kind, period) is None:
                raced += 1  # another run claimed it first
                continue
            try:
                dispatch(
                    user_id=str(t.user_id),
                    user_email=t.email,
                    event=event,
                    context=t.context,
                )
            except Exception as exc:  # noqa: BLE001 - release the claim, count, move on
                log.warning("anchor_notices: enqueue failed kind=%s err=%s", kind, type(exc).__name__)
                _release(db, t.user_id, kind, period)
                failed += 1
                continue
            sent += 1
    out(f"sent={sent}")
    out(f"skipped_already_claimed={raced}")
    out(f"failed={failed}")
    return EXIT_OK


def _claim(db: Session, user_id: UUID, kind: str, period: str) -> UUID | None:
    row = AnchorNoticeSend(user_id=user_id, kind=kind, period=period)
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return row.id


def _release(db: Session, user_id: UUID, kind: str, period: str) -> None:
    db.rollback()
    db.query(AnchorNoticeSend).filter(
        AnchorNoticeSend.user_id == user_id,
        AnchorNoticeSend.kind == kind,
        AnchorNoticeSend.period == period,
    ).delete(synchronize_session=False)
    db.commit()


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD") from None


def _parse_uuid(value: str) -> UUID:
    try:
        return UUID(value)
    except ValueError:
        raise argparse.ArgumentTypeError("use a user UUID") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("kind", choices=KINDS)
    parser.add_argument("--apply", action="store_true", help="send (default: dry run)")
    parser.add_argument("--batch", type=int, default=200)
    parser.add_argument("--pause-seconds", type=float, default=2.0)
    parser.add_argument("--window-end", type=_parse_date, help="dva_reminder: YYYY-MM-DD")
    parser.add_argument(
        "--user-id", type=_parse_uuid, help="limit the run to this one user (default: everyone)"
    )
    args = parser.parse_args(argv)
    if args.batch < 1:
        parser.error("--batch must be at least 1")
    if args.pause_seconds < 0:
        parser.error("--pause-seconds cannot be negative")

    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        return run(
            db,
            args.kind,
            apply=args.apply,
            batch=args.batch,
            pause_seconds=args.pause_seconds,
            window_end=args.window_end,
            user_id=args.user_id,
        )
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
