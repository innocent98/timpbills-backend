"""Masking and scrubbing for delivered secrets (PINs, tokens, vouchers).

``mask_tx_meta`` is for views (admin APIs). ``scrub_vtpass_payload`` is for
storage (``webhook_events.raw``). Neither mutates its input: callers keep
translating from the original payload and the transaction row keeps the
real values the user must be able to read back.
"""

from __future__ import annotations

import copy
import re
from typing import Any

from app.services.delivered_items import reveal_meta

_MASK = "****"
_REDACTED = "[REDACTED]"

# Secret-bearing keys VTPass sends, at the top level, under ``content`` and
# under ``content.transactions`` (``extras`` arrives there). Compared
# case-insensitively because the casing differs per service (Pin / pin).
_SECRET_KEYS = frozenset(
    {
        "purchased_code",
        "cards",
        "tokens",
        "pin",
        "voucher",
        "extras",
        "unique_element",
        "token",
        "maintoken",
        "gift_card_codes",
        # Sogo ePIN packs: base64 images of recharge cards.
        "epin_cards",
    }
)

# VTPass echoes our merchant account's contact details on every transaction.
_ECHOED_PII_KEYS = frozenset({"email", "phone"})


def _mask_value(value: Any) -> Any:
    # Fail closed: anything that is not a string is hidden, not passed on.
    if not isinstance(value, str):
        return _MASK
    # A value of four characters or fewer would be shown in full by "last4".
    return _MASK + value[-4:] if len(value) > 4 else _MASK


def _mask_item(item: dict) -> dict:
    if item.get("kind") == "gift_card":
        # Every field is a secret (value, serial, pin, url): keep no last 4.
        return {k: (v if k in ("kind", "expires_at") else _MASK) for k, v in item.items()}
    out = {**item, "value": _mask_value(item.get("value"))}
    # Gift cards also carry a PIN and a claim url; education items do not.
    if item.get("pin") is not None:
        out["pin"] = _mask_value(item["pin"])
    if item.get("url") is not None:
        out["url"] = _MASK
    return out


def mask_tx_meta(meta: dict | None) -> dict:
    """Copy of ``meta`` with each delivered item's ``value`` masked to
    ``****`` plus its last four characters. ``serial`` and every other key
    (``delivery_issue``, electricity ``token``) are left as they are."""
    # Sealed items are decrypted first so the support view keeps showing the
    # last four characters, exactly as it did before encryption at rest.
    out = copy.deepcopy(reveal_meta(meta)) if meta else {}
    if "delivered_items" in out:
        items = out["delivered_items"]
        if isinstance(items, list):
            out["delivered_items"] = [
                _mask_item(item)
                if isinstance(item, dict)
                else _MASK
                for item in items
            ]
        elif items is not None:
            out["delivered_items"] = _MASK
    # Bank transfer beneficiary account number (phase 6): last four only.
    acct = out.get("account_number")
    if isinstance(acct, str) and acct:
        out["account_number"] = _MASK + acct[-4:]
    # Betting funding: the operator account id, last four only.
    bet_id = out.get("account_id")
    if out.get("service_id") == "betting" and isinstance(bet_id, str) and bet_id:
        out["account_id"] = _MASK + bet_id[-4:]
    return out


def without_delivered_items(meta: dict | None) -> dict:
    """Copy of ``meta`` with only the ``delivered_items`` key removed (list
    views never carry the secrets; the detail view does)."""
    return {k: v for k, v in (meta or {}).items() if k != "delivered_items"}


# Ops flags and reconciler bookkeeping kept in ``Transaction.meta``. Staff
# eyes only: an alert record can name an admin, and none of it is for the
# customer. Admin views (``mask_tx_meta``) keep them.
INTERNAL_META_KEYS = frozenset({
    "needs_ops_review",
    # The transfer report behind a returned transfer (AML Task 9).
    "recall_report_id",
    "ops_alerts",
    "ops_review_resolved",
    "last_requery_at",
    "requery_permanent_attempts",
    "requery_not_found_since",
    # Betting AML bookkeeping: never shown to the customer (no tipping off).
    "aml_flags",
    "account_fp",
    # What VTPass pays us on a bill: business data, never the customer's.
    "provider_commission",
    # A card move an admin approved (virtual cards C8): never shown (no tipping off).
    "card_move_origin",
})


def without_internal_meta(meta: dict | None) -> dict:
    """Copy of ``meta`` without the ops-only keys, for customer-facing views."""
    return {k: v for k, v in (meta or {}).items() if k not in INTERNAL_META_KEYS}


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


def scrub_sogo_payload(payload: dict) -> dict:
    """Copy of a Sogo body that is safe to persist: ``gift_card_codes`` (and
    any other secret key) removed wherever it appears."""
    return _strip(payload)


_TOKEN_SPLIT = re.compile(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


_NIN_SUFFIXES = frozenset({"", "number", "no", "num", "id"})


def _is_nin_token(token: str) -> bool:
    """``nin``, ``nin`` + digits, or ``nin`` + number/no/num/id. Not ``ninety``."""
    if not token.startswith("nin"):
        return False
    rest = token[3:]
    return rest in _NIN_SUFFIXES or rest.isdigit()


def _is_identity_key(key: Any) -> bool:
    """True for BVN/NIN-like keys. Matches on whole tokens (split on
    non-alphanumerics and camelCase boundaries), never substrings, so
    ``running`` and ``terminal`` survive while ``bvn``, ``customerNin``,
    ``bvn_number`` and ``bvnnumber`` do not."""
    tokens = [t.lower() for t in _TOKEN_SPLIT.split(str(key)) if t]
    return any(t.startswith("bvn") or _is_nin_token(t) for t in tokens)


def _strip_identity(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _strip_identity(v) for k, v in node.items() if not _is_identity_key(k)}
    if isinstance(node, list):
        return [_strip_identity(v) for v in node]
    return node


def scrub_anchor_payload(payload: dict) -> dict:
    """Copy of an Anchor webhook body that is safe to persist: any key whose
    tokens include ``bvn``/``nin`` removed at every depth."""
    scrubbed: dict = _strip_identity(payload)
    return scrubbed


def mask_phone(e164: str | None) -> str:
    """A phone number shaped for a recipient row: "816 *** 6064" for a Nigerian
    ``+234`` number, otherwise just the last four digits. Never the full number."""
    digits = "".join(ch for ch in (e164 or "") if ch.isdigit())
    if digits.startswith("234") and len(digits) == 13:
        local = digits[3:]
        return f"{local[:3]} *** {local[-4:]}"
    return f"*** {digits[-4:]}" if len(digits) >= 4 else "***"


def mask_account_number(number: str | None) -> str | None:
    """"******6064" for a 10 digit account number: enough to recognise, not enough to pay."""
    if not number:
        return None
    return "*" * max(len(number) - 4, 0) + number[-4:]
