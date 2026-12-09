"""Backfill ``meta.token`` / ``meta.units`` on old successful electricity rows.

The receipt page reads exactly those two keys. Old rows can hold
``"Token : <digits>"`` verbatim (stored before the prefix was stripped) or no
token / units at all (finalised by requery or reconcile before those paths
wrote them). Webhook payloads are stored scrubbed (tokens removed), so the only
source for a missing token is a VTPass requery by request id, which is a read.

Rules: first write wins (a non-empty value is never replaced, only the label is
stripped), only ``success`` electricity rows are touched, the provider is asked
only for rows still missing a value, and nothing here logs a token.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.core.logger import log
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.integrations.vtpass.base import ProviderPermanentFailure, ProviderTemporaryFailure
from app.integrations.vtpass.schemas import BillDeliveryStatus
from app.services.delivered_items import extract_electricity_token_units, normalize_meter_token

_BATCH = 200


def plan_patch(meta: dict | None, raw: dict | None = None) -> dict[str, str]:
    """Keys to set on ``meta``: a cleaned existing token, or values filled from ``raw``."""
    meta = meta or {}
    patch: dict[str, str] = {}
    existing = meta.get("token")
    if isinstance(existing, str) and existing.strip():
        cleaned = normalize_meter_token(existing)
        if cleaned and cleaned != existing:
            patch["token"] = cleaned
    has_token = isinstance(existing, str) and bool(normalize_meter_token(existing))
    has_units = isinstance(meta.get("units"), str) and bool(meta["units"].strip())
    if raw and (not has_token or not has_units):
        token, units = extract_electricity_token_units(raw)
        if token and not has_token:
            patch["token"] = token
        if units and not has_units:
            patch["units"] = units
    return patch


def _missing(meta: dict) -> bool:
    return not (
        isinstance(meta.get("token"), str)
        and normalize_meter_token(meta["token"])
        and isinstance(meta.get("units"), str)
        and meta["units"].strip()
    )


async def backfill(
    db: Session, *, apply: bool, provider: Any | None = None, limit: int | None = None
) -> dict[str, int]:
    """Returns counts only. ``provider`` (a ``BillProvider``) enables requeries;
    ``limit`` caps how many requeries one run makes."""
    counts = dict.fromkeys(
        (
            "scanned", "changed", "would_requery", "requeried", "requery_skipped",
            "requery_failed", "still_missing",
        ),
        0,
    )
    last = None
    while True:
        q = select(Transaction.id).where(
            Transaction.type == TransactionType.electricity,
            Transaction.status == TransactionStatus.success,
        )
        if last is not None:
            q = q.where(Transaction.id > last)
        ids = list(db.execute(q.order_by(Transaction.id).limit(_BATCH)).scalars())
        if not ids:
            break
        last = ids[-1]
        for tx_id in ids:
            counts["scanned"] += 1
            tx = db.execute(
                select(Transaction).where(Transaction.id == tx_id)
                .with_for_update().execution_options(populate_existing=True)
            ).scalar_one()
            meta = tx.meta or {}
            patch = plan_patch(meta)
            raw = None
            if _missing({**meta, **patch}):
                if provider is None:
                    counts["still_missing"] += 1
                elif not apply:
                    counts["would_requery"] += 1
                elif limit is not None and counts["requeried"] >= limit:
                    counts["still_missing"] += 1
                else:
                    raw = await _requery(provider, tx.reference, counts)
                    if raw:
                        patch = plan_patch(meta, raw)
                    if _missing({**meta, **patch}):
                        counts["still_missing"] += 1
            if patch:
                counts["changed"] += 1
                if apply:
                    tx.meta = {**meta, **patch}
                    flag_modified(tx, "meta")
            db.commit()  # releases the row lock; a dry run changed nothing
    log.info("electricity backfill apply=%s %s", apply, counts)
    return counts


async def _requery(provider: Any, reference: str, counts: dict[str, int]) -> dict | None:
    try:
        result = await provider.requery(request_id=reference)
    except (ProviderTemporaryFailure, ProviderPermanentFailure) as exc:
        counts["requery_failed"] += 1
        log.warning("electricity backfill: requery failed ref=%s err=%s", reference, type(exc).__name__)
        return None
    counts["requeried"] += 1
    if result.status != BillDeliveryStatus.delivered:
        counts["requery_skipped"] += 1
        return None
    return result.raw or {}
