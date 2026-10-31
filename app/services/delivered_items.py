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


def _from_purchased_code(service_id: str, raw: dict) -> list[dict | None]:
    """Fallback: parse the human-readable ``purchased_code`` string.

    Formats seen in docs/captures/vtpass-education (digits/letters masked):
      jamb               "Pin : 9999999999999999"
      waec-registration  "Token: 9999999999999999999"
      waec               "Serial No:WRN999999999, Pin: 999999999999" with
                         several cards joined by "||"
    Used only when the structured field (Pin / tokens / cards) is absent."""
    text = _clean(_first(raw, "purchased_code", "Purchased_code"))
    if text is None:
        return []
    found: list[dict | None] = []
    if service_id in {"jamb", "waec-registration"}:
        # A value with no separator is not the documented format: no item.
        _, sep, val = text.partition(":")
        if sep:
            found.append(_item("pin" if service_id == "jamb" else "token", val))
    elif service_id == "waec":
        for chunk in text.split("||"):
            serial = pin = None
            for part in chunk.split(","):
                label, sep, val = part.partition(":")
                if not sep:
                    continue
                label = label.strip().lower()
                if label.startswith("serial"):
                    serial = val
                elif label == "pin":
                    pin = val
            found.append(_item("pin", pin, serial))
    return found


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

    items = [i for i in found if i is not None]
    if not items:
        items = [i for i in _from_purchased_code(service_id, raw) if i is not None]
    return items
