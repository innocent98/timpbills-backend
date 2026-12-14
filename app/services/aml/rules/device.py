"""R09 one device or one IP address used by several accounts.

The device alert is about the device, not one person: it names the most recent
account and lists the others. Device ids and IP addresses are stored only as a
keyed hash, in the key and the context: a plain hash of an IP address can be
reversed by hashing every address.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta
from typing import Literal

from pydantic import Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db.models.transaction_fact import TransactionFact
from app.db.models.user_device import UserDevice
from app.services.aml.alert_service import AlertCandidate
from app.services.aml.rules.base import Rule, RuleParams, Window, aware, chunks, doubling_step
from app.services.transaction_facts_service import keyed_tag

_LISTED = 20


class DeviceParams(RuleParams):
    device_users: int = Field(default=3, ge=2, le=500)
    device_window_days: int = Field(default=30, ge=1, le=365)
    ip_users: int = Field(default=5, ge=2, le=1000)
    ip_window_hours: int = Field(default=24, ge=1, le=168)
    ip_severity: Literal["low", "medium", "high"] = "low"


class SharedDevice(Rule):
    code = "R09"
    name = "Device or address shared by accounts"
    description = "One phone used by several accounts, or many accounts on one network address."
    params_model = DeviceParams
    default_severity = "high"

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        yield from self._shared(
            db,
            window,
            kind="device",
            model=UserDevice,
            column=UserDevice.device_id,
            seen=UserDevice.last_seen_at,
            span=timedelta(days=window.params.device_window_days),
            least=window.params.device_users,
            severity=window.severity,
        )
        # A shared network is common, so it is reported at its own, lower level.
        yield from self._shared(
            db,
            window,
            kind="ip",
            model=TransactionFact,
            column=TransactionFact.ip_address,
            seen=TransactionFact.created_at,
            span=timedelta(hours=window.params.ip_window_hours),
            least=window.params.ip_users,
            severity=window.params.ip_severity,
        )

    def _shared(self, db, window, *, kind, model, column, seen, span, least, severity):
        fresh = [
            value
            for (value,) in db.query(column)
            .filter(column.isnot(None), seen >= window.since, seen <= window.now)
            .distinct()
            .all()
        ]
        for batch in chunks(fresh):
            shared = [
                value
                for (value,) in db.query(column)
                .filter(column.in_(batch), seen > window.now - span, seen <= window.now)
                .group_by(column)
                .having(func.count(func.distinct(model.user_id)) >= least)
                .all()
            ]
            for value in shared:
                rows = (
                    db.query(model.user_id, func.max(seen))
                    .filter(column == value, seen > window.now - span, seen <= window.now)
                    .group_by(model.user_id)
                    .order_by(func.max(seen).desc())
                    .all()
                )
                latest_user, latest_at = rows[0]
                if isinstance(latest_at, str):  # SQLite aggregate of a datetime
                    latest_at = window.now
                yield window.candidate(
                    user_id=latest_user,
                    # Each further account on one phone is news. A mobile network
                    # address can be shared by thousands: again only on doubling.
                    subject=(
                        f"{kind}:{keyed_tag(value)}:"
                        f"{len(rows) if kind == 'device' else doubling_step(len(rows), least)}"
                    ),
                    at=aware(latest_at),
                    severity=severity,
                    cooldown=span,
                    context={
                        "shared": kind,
                        "accounts": len(rows),
                        "user_ids": [str(uid) for uid, _ in rows[:_LISTED]],
                    },
                )
