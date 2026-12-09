"""Seal (or unseal) ``delivered_items`` on every existing transaction row.

Used by the encryption-at-rest data migration and runnable by hand for key
rotation drills. Idempotent in both directions (a second run changes nothing)
and safe to re-run after a crash: each row is rewritten on its own under a row
lock and sealing skips items that are already sealed.

Never logs a value; counts only.
"""

from __future__ import annotations

import json
from typing import Literal

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from app.core import item_crypto
from app.core.config import FAKE_ELIGIBLE_ENVS, settings
from app.core.item_keyring import ItemCryptoNotConfigured
from app.core.logger import log
from app.services.delivered_items import reveal_items, seal_items

Direction = Literal["seal", "unseal"]


def _select(dialect: str) -> sa.TextClause:
    if dialect == "postgresql":
        return sa.text(
            "SELECT id, meta FROM transactions"
            " WHERE meta ? 'delivered_items' AND id > :last"
            " ORDER BY id LIMIT :n FOR UPDATE"
        )
    return sa.text(
        "SELECT id, meta FROM transactions"
        " WHERE json_extract(meta, '$.delivered_items') IS NOT NULL AND id > :last"
        " ORDER BY id LIMIT :n"
    )


_UPDATE_PG = sa.text("UPDATE transactions SET meta = CAST(:m AS JSONB) WHERE id = :id")
_UPDATE_OTHER = sa.text("UPDATE transactions SET meta = :m WHERE id = :id")


def _update(dialect: str) -> sa.TextClause:
    return _UPDATE_PG if dialect == "postgresql" else _UPDATE_OTHER


def _has_unsealed(items: list) -> bool:
    return any(isinstance(i, dict) and "enc" not in i for i in items)


def _has_sealed(items: list) -> bool:
    return any(isinstance(i, dict) and "enc" in i for i in items)


def backfill(
    conn: Connection, *, direction: Direction, batch_size: int = 200
) -> dict[str, int]:
    if direction == "seal" and not item_crypto.is_configured():
        if settings.ENVIRONMENT.strip().lower() in FAKE_ELIGIBLE_ENVS:
            log.warning("delivered items backfill: no key in a dev-like env, skipping seal")
            return {"scanned": 0, "changed": 0}
        raise ItemCryptoNotConfigured("ITEM_ENCRYPTION_KEYS is not set")

    dialect = conn.dialect.name
    select, update = _select(dialect), _update(dialect)
    scanned = changed = 0
    # Keyset start below every uuid (Postgres rejects "" for a uuid column).
    last: object = "00000000-0000-0000-0000-000000000000" if dialect == "postgresql" else ""
    while True:
        rows = conn.execute(select, {"last": last, "n": batch_size}).all()
        if not rows:
            break
        for row_id, meta in rows:
            last = row_id if dialect == "postgresql" else str(row_id)
            scanned += 1
            meta = json.loads(meta) if isinstance(meta, str) else meta
            items = (meta or {}).get("delivered_items")
            if not isinstance(items, list) or not items:
                continue
            if direction == "seal":
                if not _has_unsealed(items):
                    continue
                new_items = seal_items(items)
            else:
                if not _has_sealed(items):
                    continue
                new_items = reveal_items(items)
                if any(isinstance(i, dict) and i.get("unavailable") for i in new_items):
                    # Writing back would destroy the only copy of a code.
                    raise RuntimeError(
                        "undecryptable delivered item found; refusing to unseal "
                        "(check ITEM_ENCRYPTION_KEYS holds the key it was sealed with)"
                    )
            if new_items == items:
                continue
            conn.execute(update, {"id": row_id, "m": json.dumps({**meta, "delivered_items": new_items})})
            changed += 1
        if len(rows) < batch_size:
            break
    log.info("delivered items backfill: direction=%s scanned=%d changed=%d", direction, scanned, changed)
    return {"scanned": scanned, "changed": changed}
