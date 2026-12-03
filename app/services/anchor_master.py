"""Resolve the organisation's MASTER account id (L14), cached in Redis."""

from __future__ import annotations

from typing import Any

from redis.exceptions import RedisError

from app.core.logger import log
from app.integrations.anchor.errors import AnchorError
from app.services.anchor_money_errors import PaymentsUnavailable

MASTER_CACHE_KEY = "anchor:master_account_id"
MASTER_CACHE_TTL_SECONDS = 3600


async def get_master_account_id(client: Any, redis: Any) -> str:
    """Exactly one MASTER account is required; anything else (none, several,
    Anchor unreachable) raises ``PaymentsUnavailable`` so no money moves."""
    try:
        cached = await redis.get(MASTER_CACHE_KEY)
    except RedisError as exc:
        log.warning("anchor_master: cache read failed err=%s", type(exc).__name__)
        cached = None
    if cached:
        return cached if isinstance(cached, str) else cached.decode()
    try:
        accounts = await client.list_org_accounts("MASTER")
    except AnchorError as exc:
        log.error("anchor_master_lookup_failed status=%s", exc.status)
        raise PaymentsUnavailable("master account lookup failed") from exc
    if len(accounts) != 1:
        log.error("anchor_master_not_unique count=%s", len(accounts))
        raise PaymentsUnavailable("exactly one MASTER account is required")
    master_id: str = accounts[0].id
    try:
        await redis.set(MASTER_CACHE_KEY, master_id, ex=MASTER_CACHE_TTL_SECONDS)
    except RedisError as exc:
        log.warning("anchor_master: cache write failed err=%s", type(exc).__name__)
    return master_id
