"""Delivered items (PINs, tokens, vouchers) from a VTPass delivered result.

Education and Showmax purchases deliver something the user must be able
to read back later. The shapes differ per service, so extraction lives
here and ``BillService.apply_provider_result`` persists the output once.

Values are secrets: callers must never log them or copy them into
notification_logs, webhook_events.raw, idempotency cache or admin APIs.
"""

from __future__ import annotations

from typing import Any

DELIVERABLE_SERVICES = {"waec", "waec-registration", "jamb", "showmax"}


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _first(d: dict, *keys: str) -> Any:
    for key in keys:
        if key in d:
            return d[key]
    return None


def _as_list(value: Any) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _item(kind: str, value: Any, serial: Any = None) -> dict | None:
    cleaned = _clean(value)
    if cleaned is None:
        return None
    return {"kind": kind, "value": cleaned, "serial": _clean(serial)}


def extract_delivered_items(service_id: str, raw: dict) -> list[dict]:
    """Return ``[{"kind", "value", "serial"}]`` for a delivered response.

    Every item the provider sent is kept (sandbox returned 3 cards for
    quantity 2). An empty list means nothing usable was found."""
    raw = raw or {}
    found: list[dict | None] = []

    if service_id == "jamb":
        # Arrives as "Pin : 3678251321392432".
        text = _clean(_first(raw, "Pin", "pin"))
        if text is not None:
            found.append(_item("pin", text.split(":", 1)[-1]))
    elif service_id == "waec":
        for card in _as_list(_first(raw, "cards", "Cards")):
            if isinstance(card, dict):
                found.append(
                    _item(
                        "pin",
                        _first(card, "Pin", "pin"),
                        _first(card, "Serial", "serial"),
                    )
                )
    elif service_id == "waec-registration":
        for token in _as_list(_first(raw, "tokens", "Tokens")):
            found.append(_item("token", token))
    elif service_id == "showmax":
        for voucher in _as_list(_first(raw, "Voucher", "voucher")):
            found.append(_item("voucher", voucher))

    return [i for i in found if i is not None]
