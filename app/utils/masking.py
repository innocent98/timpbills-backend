"""Masking and scrubbing for delivered secrets (PINs, tokens, vouchers).

``mask_tx_meta`` is for views (admin APIs). ``scrub_vtpass_payload`` is for
storage (``webhook_events.raw``). Neither mutates its input: callers keep
translating from the original payload and the transaction row keeps the
real values the user must be able to read back.
"""

from __future__ import annotations

import copy
from typing import Any

_MASK = "****"
_REDACTED = "[REDACTED]"

# Secret-bearing keys VTPass sends, at the top level, under ``content`` and
# under ``content.transactions`` (``extras`` arrives there). Compared
# case-insensitively because the casing differs per service (Pin / pin).
_SECRET_KEYS = frozenset({"purchased_code", "cards", "tokens", "pin", "voucher", "extras"})

# VTPass echoes our merchant account's contact details on every transaction.
_ECHOED_PII_KEYS = frozenset({"email", "phone"})


def _mask_value(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    # A value of four characters or fewer would be shown in full by "last4".
    return _MASK + value[-4:] if len(value) > 4 else _MASK


def mask_tx_meta(meta: dict | None) -> dict:
    """Copy of ``meta`` with each delivered item's ``value`` masked to
    ``****`` plus its last four characters. ``serial`` and every other key
    (``delivery_issue``, electricity ``token``) are left as they are."""
    out = copy.deepcopy(meta) if meta else {}
    items = out.get("delivered_items")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and "value" in item:
                item["value"] = _mask_value(item["value"])
    return out


def _strip(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _strip(v) for k, v in node.items() if str(k).lower() not in _SECRET_KEYS}
    if isinstance(node, list):
        return [_strip(v) for v in node]
    return node


def scrub_vtpass_payload(payload: dict) -> dict:
    """Copy of a VTPass body that is safe to persist: secret keys removed
    wherever they appear, echoed ``email``/``phone`` under
    ``content.transactions`` replaced."""
    out = _strip(payload)
    content = out.get("content") if isinstance(out, dict) else None
    txs = content.get("transactions") if isinstance(content, dict) else None
    if isinstance(txs, dict):
        for key in list(txs):
            if key.lower() in _ECHOED_PII_KEYS:
                txs[key] = _REDACTED
    return out
