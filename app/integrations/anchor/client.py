"""Anchor BaaS HTTP client (async).

Shapes come from the 2026-12-01 sandbox captures. A failed transfer is a
normal TransferResult with status FAILED (HTTP 201), never an exception.
POSTs are never retried here: a retried transfer could double-spend, so the
caller reconciles by reference instead. Only idempotent GETs retry.
The x-anchor-key header and request/response bodies are never logged.
"""

import asyncio
from typing import Any
from urllib.parse import quote

import httpx

from app.core.config import settings
from app.integrations.anchor.errors import (
    AnchorDuplicateReference,
    AnchorError,
    AnchorUnavailable,
)
from app.integrations.anchor.schemas import Balance, OrgAccount, TransferResult

_TIMEOUT = 20.0
_RETRY_BACKOFFS = (0.5, 1.0, 2.0)
_UNAVAILABLE_STATUSES = (502, 503, 504)
_STATUSES = {"PENDING", "COMPLETED", "FAILED", "REVERSED"}
_KINDS = {"BOOK_TRANSFER": "BOOK", "NIP_TRANSFER": "NIP"}

_HTTP_LIMITS = httpx.Limits(max_keepalive_connections=10, max_connections=20)
_shared_client: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _shared_client
    if _shared_client is None:
        _shared_client = httpx.AsyncClient(limits=_HTTP_LIMITS)
    return _shared_client


async def shutdown_http() -> None:
    global _shared_client
    if _shared_client is not None:
        await _shared_client.aclose()
        _shared_client = None


async def _sleep(seconds: float) -> None:
    """Backoff sleep, a module-level seam so tests can patch it."""
    await asyncio.sleep(seconds)


def _error_detail(r: httpx.Response) -> str:
    try:
        body = r.json()
    except ValueError:
        return f"HTTP {r.status_code}"
    if isinstance(body, dict):
        errors = body.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            detail = errors[0].get("detail") or errors[0].get("title")
            if isinstance(detail, str) and detail:
                return detail
    return f"HTTP {r.status_code}"


def _parse_transfer(body: Any) -> TransferResult:
    data = body.get("data") if isinstance(body, dict) else None
    attrs = data.get("attributes") if isinstance(data, dict) else None
    if not isinstance(data, dict) or not isinstance(attrs, dict):
        raise AnchorUnavailable(200, "unreadable_response")
    status = attrs.get("status")
    kind = _KINDS.get(str(data.get("type")))
    amount = attrs.get("amount")
    if (
        not data.get("id")
        or not attrs.get("reference")
        or status not in _STATUSES
        or kind is None
        or not isinstance(amount, int)
        or isinstance(amount, bool)
    ):
        # A 2xx we cannot read proves nothing about the outcome.
        raise AnchorUnavailable(200, "unreadable_response")
    reason = attrs.get("failureReason")
    return TransferResult(
        id=str(data["id"]),
        reference=str(attrs["reference"]),
        status=status,
        amount_kobo=amount,
        failure_reason=reason if isinstance(reason, str) else None,
        kind=kind,  # type: ignore[arg-type]
    )


class AnchorClient:
    def __init__(self) -> None:
        self._base = settings.ANCHOR_BASE_URL.rstrip("/")
        self._key = settings.ANCHOR_API_KEY or ""

    def __repr__(self) -> str:
        return f"AnchorClient(base={self._base!r})"

    # ── public API ───────────────────────────────────────────────────────
    async def list_org_accounts(self, account_type: str | None = None) -> list[OrgAccount]:
        path = "/api/v1/accounts"
        if account_type:
            path += f"?accountType={quote(account_type, safe='')}"
        body = await self._request("GET", path)
        items = body.get("data")
        if not isinstance(items, list):
            raise AnchorUnavailable(200, "unreadable_response")
        out: list[OrgAccount] = []
        for item in items:
            attrs = item.get("attributes") if isinstance(item, dict) else None
            if isinstance(attrs, dict) and item.get("id") and attrs.get("type"):
                out.append(OrgAccount(id=str(item["id"]), account_type=str(attrs["type"])))
        return out

    async def get_balance(self, account_id: str) -> Balance:
        body = await self._request("GET", f"/api/v1/accounts/balance/{quote(account_id, safe='')}")
        d: Any = body.get("data")
        try:
            return Balance(
                available_kobo=d["availableBalance"],
                ledger_kobo=d["ledgerBalance"],
                hold_kobo=d["hold"],
                pending_kobo=d["pending"],
            )
        except (TypeError, KeyError, ValueError):
            raise AnchorUnavailable(200, "unreadable_response") from None

    async def create_book_transfer(
        self,
        *,
        source_account_id: str,
        destination_account_id: str,
        amount_kobo: int,
        reference: str,
        reason: str,
    ) -> TransferResult:
        payload = {
            "data": {
                "type": "BookTransfer",
                "attributes": {
                    "currency": "NGN",
                    "amount": amount_kobo,
                    "reason": reason,
                    "reference": reference,
                },
                "relationships": {
                    "account": {"data": {"type": "DepositAccount", "id": source_account_id}},
                    "destinationAccount": {
                        "data": {"type": "DepositAccount", "id": destination_account_id}
                    },
                },
            }
        }
        return _parse_transfer(await self._request("POST", "/api/v1/transfers", json=payload))

    async def get_transfer_by_reference(self, reference: str) -> TransferResult | None:
        try:
            body = await self._request(
                "GET", f"/api/v1/transfers/by-reference/{quote(reference, safe='')}"
            )
        except AnchorError as exc:
            if exc.status == 404 and not isinstance(exc, AnchorUnavailable):
                return None
            raise
        return _parse_transfer(body)

    # ── transport ────────────────────────────────────────────────────────
    async def _request(
        self, method: str, path: str, json: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        retries = len(_RETRY_BACKOFFS) if method == "GET" else 0
        attempt = 0
        while True:
            try:
                return await self._send_once(method, path, json)
            except AnchorUnavailable:
                if attempt >= retries:
                    raise
                await _sleep(_RETRY_BACKOFFS[attempt])
                attempt += 1

    async def _send_once(
        self, method: str, path: str, json: dict[str, Any] | None
    ) -> dict[str, Any]:
        headers = {"x-anchor-key": self._key, "Content-Type": "application/json"}
        try:
            r = await _http().request(
                method, f"{self._base}{path}", json=json, headers=headers, timeout=_TIMEOUT
            )
        except httpx.TransportError as exc:
            raise AnchorUnavailable(0, type(exc).__name__) from None
        status = r.status_code
        if 200 <= status < 300:
            try:
                parsed = r.json()
            except ValueError:
                raise AnchorUnavailable(status, "non_json_response") from None
            if not isinstance(parsed, dict):
                raise AnchorUnavailable(status, "unreadable_response")
            return parsed
        detail = _error_detail(r)
        if status in _UNAVAILABLE_STATUSES:
            raise AnchorUnavailable(status, detail)
        if status == 400 and "already exists" in detail.lower():
            raise AnchorDuplicateReference(status, detail)
        raise AnchorError(status, detail)
