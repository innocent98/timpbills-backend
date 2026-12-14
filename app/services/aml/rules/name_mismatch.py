"""R10 bank transfers to many names unlike the sender's verified name."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import timedelta
from decimal import Decimal

from pydantic import Field
from sqlalchemy.orm import Session

from app.db.models._enums import TransactionType
from app.db.models.user import User
from app.services.aml.alert_service import AlertCandidate
from app.services.aml.rules.base import Rule, RuleParams, Window, naira, refs, within


def name_parts(name: str | None) -> frozenset[str]:
    """Words of two letters or more (initials match too much to mean anything)."""
    return frozenset(w for w in re.findall(r"[^\W\d_]+", (name or "").lower()) if len(w) > 1)


class NameMismatchParams(RuleParams):
    min_names: int = Field(default=3, ge=1, le=100)
    min_total: Decimal = Field(default=Decimal("200000"), ge=1000, le=1_000_000_000)
    window_days: int = Field(default=7, ge=1, le=30)


class NameMismatch(Rule):
    code = "R10"
    name = "Transfers to unrelated names"
    description = "Bank transfers to several names sharing no part with the sender's name."
    params_model = NameMismatchParams
    default_severity = "low"

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: NameMismatchParams = window.params
        span = timedelta(days=p.window_days)
        by_user = window.events(span)
        if not by_user:
            return
        # Only a BVN checked name counts as the sender's verified name.
        verified = dict(
            db.query(User.id, User.full_name)
            .filter(User.id.in_(list(by_user)), User.bvn_bidx.isnot(None))
            .all()
        )
        for user_id, events in by_user.items():
            own = name_parts(verified.get(user_id))
            if not own:
                continue
            other = []
            for e in events:
                if e.type != TransactionType.bank_transfer:
                    continue
                parts = name_parts(e.counterparty_name)
                if parts and not parts & own:
                    other.append((parts, e))
            for _parts, e in ((n, e) for n, e in other if window.is_new(e)):
                group = within([x for _n, x in other], e.at, span)
                names = {name_parts(x.counterparty_name) for x in group}
                total = sum((x.amount for x in group), Decimal(0))
                if len(names) >= p.min_names and total >= p.min_total:
                    yield window.candidate(
                        user_id=user_id,
                        subject=str(user_id),
                        at=e.at,
                        cooldown=span,
                        context={
                            "different_names": len(names),
                            "total": naira(total),
                            "references": refs(group),
                        },
                    )
                    break
