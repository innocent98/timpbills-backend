"""The caller's own most used banks for "Select bank".

Derived only from the caller's own bank transfers (no cross-user popularity, no
heuristics): the banks of their last ``WINDOW`` sends that are pending,
processing or settled, ranked by how often they were used, ties to the most
recent. Failed and refunded sends do not count. The name comes from the live
bank list, and a bank that is no longer in that list is dropped, so every row
returned can be chosen on the screen.
"""

from collections import Counter

from sqlalchemy.orm import Session

from app.db.models._enums import TransactionStatus as S
from app.db.models._enums import TransactionType as T
from app.db.models.transaction import Transaction

WINDOW = 200
DEFAULT_LIMIT = 5
MAX_LIMIT = 20
_COUNTED = (S.pending, S.processing, S.success)


def frequent_banks(db: Session, user_id, banks: list[dict], limit: int = DEFAULT_LIMIT) -> list[dict]:
    """``banks`` is the live list (``[{"code", "name"}]``)."""
    names = {b["code"]: b["name"] for b in banks}
    rows = (
        db.query(Transaction.meta)
        .filter(
            Transaction.user_id == user_id,
            Transaction.type == T.bank_transfer,
            Transaction.status.in_(_COUNTED),
        )
        .order_by(Transaction.created_at.desc())
        .limit(WINDOW)
        .all()
    )
    uses: Counter[str] = Counter()
    first_seen: dict[str, int] = {}  # newest first, so a lower index is more recent
    for i, (meta,) in enumerate(rows):
        code = meta.get("bank_code") if isinstance(meta, dict) else None
        if isinstance(code, str) and code in names:
            uses[code] += 1
            first_seen.setdefault(code, i)
    ranked = sorted(uses, key=lambda c: (-uses[c], first_seen[c]))
    return [{"code": c, "name": names[c]} for c in ranked[:limit]]
