"""One-off: transaction_facts rows for transactions created before AML Task 6a.

New transactions get their facts row from TransactionService in the same
database transaction. This fills in the older ones, from what each row kept:

  bank_transfer   bank key (hashed account number), beneficiary name, mask
  p2p_sent        user key of the recipient (from the Anchor book transfer)
  p2p_received    user key of the sender (book transfer, else the sender's row)
  wallet_funding  sender name and masked account (no key: the full sender
                  account was never stored)
  everything else direction only

Device id, ip and build are unknown for old rows and stay empty. Rows are
marked ``source = 'backfill'``.

    poetry run python scripts/backfill_transaction_facts.py            # dry run
    poetry run python scripts/backfill_transaction_facts.py --apply    # writes

A rerun is a no-op (only transactions without a facts row are read). Prints
counts only: no names, account numbers, ids or references.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

KEYS = ("missing", "would_write", "written", "with_counterparty_key", "failed")


def _p2p_counterparty(db, tx):
    from app.db.models._enums import TransactionType
    from app.db.models.anchor_book_transfer import AnchorBookTransfer
    from app.db.models.transaction import Transaction
    from app.services import transaction_facts_service as facts

    meta = tx.meta if isinstance(tx.meta, dict) else {}
    other = None
    if tx.type is TransactionType.p2p_sent:
        other = (
            db.query(AnchorBookTransfer.counterparty_user_id)
            .filter(AnchorBookTransfer.transaction_id == tx.id)
            .scalar()
        )
        name = meta.get("recipient_name")
    else:
        other = (
            db.query(AnchorBookTransfer.user_id)
            .filter(AnchorBookTransfer.recipient_transaction_id == tx.id)
            .scalar()
        )
        ref = meta.get("counterparty_reference")
        if other is None and isinstance(ref, str):
            other = db.query(Transaction.user_id).filter(Transaction.reference == ref).scalar()
        name = meta.get("sender_name")
    if other is None:
        return None
    return facts.user_counterparty(other, name=name if isinstance(name, str) else None)


def _missing_page(db, after, limit: int):
    from app.db.models.transaction import Transaction
    from app.db.models.transaction_fact import TransactionFact

    q = (
        db.query(Transaction)
        .outerjoin(TransactionFact, TransactionFact.transaction_id == Transaction.id)
        .filter(TransactionFact.transaction_id.is_(None))
    )
    if after is not None:
        q = q.filter(Transaction.id > after)
    return q.order_by(Transaction.id).limit(limit).all()


def run(db, *, apply: bool, batch: int = 1000) -> Counter:
    from app.db.models._enums import TransactionType
    from app.services import transaction_facts_service as facts

    out: Counter = Counter()
    after = None
    while True:
        page = _missing_page(db, after, batch)
        if not page:
            break
        after = page[-1].id
        rows = []
        for tx in page:
            out["missing"] += 1
            cp = None
            try:
                if tx.type in (TransactionType.p2p_sent, TransactionType.p2p_received):
                    cp = _p2p_counterparty(db, tx)
            except Exception:  # noqa: BLE001 - counted; the row still gets a fact
                out["failed"] += 1
            fact = facts.build_fact(tx, counterparty=cp, source="backfill")
            if fact.counterparty_key:
                out["with_counterparty_key"] += 1
            rows.append(fact)
        if not apply:
            out["would_write"] += len(rows)
            continue
        try:
            db.add_all(rows)
            db.commit()
            out["written"] += len(rows)
        except Exception:  # noqa: BLE001 - counted, never printed (may carry PII)
            db.rollback()
            out["failed"] += len(rows)
            break
    return out


def main(argv: list[str] | None = None, db=None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="write the rows")
    parser.add_argument("--batch", type=int, default=1000)
    args = parser.parse_args(argv)

    own = db is None
    if own:
        from app.db.session import SessionLocal

        db = SessionLocal()
    try:
        c = run(db, apply=args.apply, batch=max(1, args.batch))
    finally:
        if own:
            db.close()
    print("mode: apply" if args.apply else "mode: dry run (nothing written)")
    for key in KEYS:
        print(f"{key}: {c.get(key, 0)}")
    return 1 if c.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())
