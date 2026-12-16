"""Delivered items (PINs, tokens, vouchers) from a VTPass delivered result.

Education and Showmax purchases deliver something the user must be able
to read back later. The shapes differ per service, so extraction lives
here and ``BillService.apply_provider_result`` persists the output once.

Values are secrets: callers must never log them or copy them into
notification_logs, webhook_events.raw, idempotency cache or admin APIs.
"""

from __future__ import annotations

import json
import re
from typing import Any

from app.core import item_crypto
from app.core.config import FAKE_ELIGIBLE_ENVS, settings
from app.core.item_keyring import ItemCryptoNotConfigured
from app.core.logger import log

DELIVERABLE_SERVICES = {"waec", "waec-registration", "jamb", "showmax"}


_TOKEN_PREFIX = re.compile(r"^\s*token\s*:?\s*", re.IGNORECASE)


def normalize_meter_token(value: Any) -> str:
    """Strip VTPass's ``"Token : "`` label (any spacing / case) and trim.

    The sandbox returns ``"Token : 26362054405982757802"``; the app and the
    notifications want the bare token. Anything else is returned trimmed."""
    if value is None:
        return ""
    return _TOKEN_PREFIX.sub("", str(value)).strip()


def extract_electricity_token_units(raw: dict) -> tuple[str | None, str | None]:
    """Pull ``(token, units)`` out of an electricity provider response.

    ``raw`` has two shapes: the sync client lifts ``token`` / ``units`` to the
    top level, while a webhook / requery / reconcile result carries the whole
    VTPass envelope (``content.transactions.{token, units}``, captured in the
    2026-08-15 sandbox run). ``purchased_code`` / ``mainToken`` are tolerated
    fallbacks that have NOT been seen in a captured electricity payload.
    The token is returned prefix-stripped; either value is None when absent."""
    raw = raw or {}
    content = raw.get("content")
    txn = content.get("transactions") if isinstance(content, dict) else None
    txn = txn if isinstance(txn, dict) else {}
    token = None
    for source, key in (
        (raw, "token"), (txn, "token"), (raw, "mainToken"),
        (txn, "mainToken"), (raw, "purchased_code"), (txn, "purchased_code"),
    ):
        cleaned = normalize_meter_token(source.get(key))
        # The fallback keys are unverified for electricity: accept them only
        # when they look like a token, never a combined free-text string.
        if key != "token" and not re.fullmatch(r"[\d\- ]+", cleaned):
            continue
        if cleaned:
            token = cleaned
            break
    units = None
    for source, key in ((raw, "units"), (txn, "units")):
        text = _clean(source.get(key))
        if text:
            units = text
            break
    return token, units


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


_GC_VALUE_KEYS = ("code", "card_code", "redemption_code", "card_number", "pin_code")
_GC_SERIAL_KEYS = ("card_number", "serial", "serial_number")
_GC_PIN_KEYS = ("pin", "card_pin", "pin_code")
_GC_URL_KEYS = ("claim_url", "url", "redemption_url", "link")
_GC_EXPIRY_KEYS = ("expiry", "expires_at", "expiry_date")


def _first_clean(d: dict, keys: tuple[str, ...], skip: str | None = None) -> tuple[str | None, str | None]:
    """First non-empty cleaned value among ``keys`` (excluding ``skip``),
    with the key it came from."""
    for key in keys:
        if key == skip:
            continue
        cleaned = _clean(d.get(key))
        if cleaned is not None:
            return cleaned, key
    return None, None


def parse_gift_card_codes(raw: list) -> list[dict]:
    """Normalise Sogo's ``gift_card_codes`` into delivered items.

    Sogo's exact field names are unconfirmed, so each field accepts several
    spellings. Elements with neither a value nor a url are dropped; only the
    key names of a dropped element are logged, never a value."""
    items: list[dict] = []
    for element in raw if isinstance(raw, list) else []:
        if isinstance(element, str):
            text = _clean(element)
            if text is not None:
                items.append({"kind": "gift_card", "value": text})
            continue
        if not isinstance(element, dict):
            log.warning("gift card code element skipped: type=%s", type(element).__name__)
            continue
        value, value_key = _first_clean(element, _GC_VALUE_KEYS)
        serial, _ = _first_clean(element, _GC_SERIAL_KEYS, skip=value_key)
        pin, _ = _first_clean(element, _GC_PIN_KEYS, skip=value_key)
        url, _ = _first_clean(element, _GC_URL_KEYS)
        expires_at, _ = _first_clean(element, _GC_EXPIRY_KEYS)
        if value is None and url is None:
            log.warning(
                "gift card code element skipped: keys=%s", sorted(str(k) for k in element)
            )
            continue
        items.append(
            {
                "kind": "gift_card",
                "value": value,
                "serial": serial,
                "pin": pin,
                "url": url,
                "expires_at": expires_at,
            }
        )
    return items


# ── Encryption at rest ──────────────────────────────────────────────────
#
# A sealed item keeps ``kind``, ``serial`` and ``expires_at`` readable (none
# redeems on its own, and admin tooling shows the serial) and moves the three
# redeemable fields into one AES-GCM envelope: ``{"kind", "serial", "enc"}``.
# ``enc`` is ``item_crypto`` 's ``"<key_id>:<b64>"`` token over a JSON object of
# ``value`` / ``pin`` / ``url``. An item with no ``enc`` is legacy plaintext and
# is read as is, so sealing can be rolled out and the data migration run later.

_SECRET_FIELDS = ("value", "pin", "url")


def _seal_item(item: Any) -> Any:
    if not isinstance(item, dict) or "enc" in item:
        return item
    if all(item.get(f) is None for f in _SECRET_FIELDS):
        return item  # nothing redeemable to hide
    # Keep keys that were present as None too, so a round trip is exact.
    secrets = {f: item[f] for f in _SECRET_FIELDS if f in item}
    sealed = {k: v for k, v in item.items() if k not in _SECRET_FIELDS}
    sealed["enc"] = item_crypto.encrypt_text(json.dumps(secrets, separators=(",", ":")))
    return sealed


def seal_items(items: Any) -> list:
    """Encrypt the redeemable fields of each item. Idempotent.

    Without a key: dev-like environments store plaintext (so local work needs
    no setup); anywhere else raises ``ItemCryptoNotConfigured`` rather than
    quietly storing a code in the clear."""
    if not isinstance(items, list):
        return []
    if not item_crypto.is_configured():
        if settings.ENVIRONMENT.strip().lower() in FAKE_ELIGIBLE_ENVS:
            return list(items)
        raise ItemCryptoNotConfigured("ITEM_ENCRYPTION_KEYS is not set")
    return [_seal_item(i) for i in items]


def _reveal_item(item: Any) -> Any:
    if not isinstance(item, dict) or "enc" not in item:
        return item
    out = {k: v for k, v in item.items() if k != "enc"}
    try:
        out.update(json.loads(item_crypto.decrypt_text(str(item["enc"]))))
    except (ValueError, ItemCryptoNotConfigured):
        # Withhold rather than 500 the whole transaction. Never log the token.
        log.error("delivered item could not be decrypted: kind=%s", item.get("kind"))
        out.update({f: None for f in _SECRET_FIELDS})
        out["unavailable"] = True
    return out


def reveal_items(items: Any) -> list:
    """Plaintext copy of ``items``: sealed ones decrypted, legacy ones as is."""
    if not isinstance(items, list):
        return []
    return [_reveal_item(i) for i in items]


def _map_meta(meta: dict | None, fn) -> dict:
    out = dict(meta or {})
    if isinstance(out.get("delivered_items"), list):
        out["delivered_items"] = fn(out["delivered_items"])
    return out


def seal_meta(meta: dict | None) -> dict:
    """Copy of ``meta`` with ``delivered_items`` sealed (other keys untouched)."""
    return _map_meta(meta, seal_items)


def reveal_meta(meta: dict | None) -> dict:
    """Copy of ``meta`` with ``delivered_items`` decrypted, for the owner's view."""
    return _map_meta(meta, reveal_items)


def unseal_meta(meta: dict | None) -> dict:
    """Same as ``reveal_meta``; the name the downgrade migration reads best with."""
    return reveal_meta(meta)
