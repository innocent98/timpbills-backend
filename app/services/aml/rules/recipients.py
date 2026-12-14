"""R05 many new recipients and R11 many senders in (mule pattern)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta

from pydantic import Field
from sqlalchemy.orm import Session

from app.services.aml.alert_service import AlertCandidate
from app.services.aml.rules.base import Rule, RuleParams, Window, first_paid, refs, within
from app.services.aml.rules.large import is_recipient


class NewRecipientsParams(RuleParams):
    min_new: int = Field(default=5, ge=2, le=500)
    window_hours: int = Field(default=24, ge=1, le=168)


class NewRecipients(Rule):
    code = "R05"
    name = "Many new recipients"
    description = "Money sent to several people or accounts never paid before."
    params_model = NewRecipientsParams

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: NewRecipientsParams = window.params
        span = timedelta(hours=p.window_hours)
        for user_id, events in window.events(span).items():
            sent = [e for e in events if e.is_transfer and is_recipient(e.counterparty_key)]
            new = [e for e in sent if window.is_new(e)]
            if not new:
                continue
            paid = first_paid(db, user_id, [e.counterparty_key for e in sent])
            firsts = [e for e in sent if paid.get(e.counterparty_key) == e.at]
            for e in new:
                group = within(firsts, e.at, span)
                if len({x.counterparty_key for x in group}) >= p.min_new:
                    yield window.candidate(
                        user_id=user_id,
                        subject=str(user_id),
                        at=e.at,
                        cooldown=span,
                        context={
                            "new_recipients": len({x.counterparty_key for x in group}),
                            "references": refs(group),
                        },
                    )
                    break


class ManySendersParams(RuleParams):
    min_senders: int = Field(default=10, ge=2, le=500)
    window_hours: int = Field(default=24, ge=1, le=168)


class ManySenders(Rule):
    code = "R11"
    name = "Money from many senders"
    description = "Credits from many different senders in a short time."
    params_model = ManySendersParams

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: ManySendersParams = window.params
        span = timedelta(hours=p.window_hours)

        def sender(e) -> str | None:
            name = " ".join((e.counterparty_name or "").lower().split())
            return e.counterparty_key or (f"name:{name}" if name else None)

        for user_id, events in window.events(span).items():
            credits = [e for e in events if e.is_credit and sender(e)]
            for e in (e for e in credits if window.is_new(e)):
                group = within(credits, e.at, span)
                senders = {sender(x) for x in group}
                if len(senders) >= p.min_senders:
                    yield window.candidate(
                        user_id=user_id,
                        subject=str(user_id),
                        at=e.at,
                        cooldown=span,
                        context={"senders": len(senders), "references": refs(group)},
                    )
                    break
