"""Sogo gift card HTTP client.

Sogo does not document its response shapes (spec section 3), so parsing is
tolerant: lists may sit at the top level or under a wrapper key, and each
field accepts several spellings. Error messages carry only the error code
and status, never a body, because bodies can contain gift card codes.
"""

import re
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.core.config import settings
from app.core.logger import log
from app.integrations.sogo.errors import (
    SogoNotFound,
    SogoPermanentError,
    SogoTemporaryError,
)
from app.integrations.sogo.schemas import (
    SogoBetAccount,
    SogoCountry,
    SogoEpinStock,
    SogoProduct,
    SogoQuote,
    SogoTransaction,
)

_READ_TIMEOUT = 10.0
_BUY_TIMEOUT = 30.0

_HTTP_LIMITS = httpx.Limits(max_keepalive_connections=10, max_connections=20)
_shared_client: httpx.AsyncClient | None = None

_CODE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_STATUSES = {"processing", "completed", "failed", "refunded", "cancelled"}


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


# ── parsing helpers ──────────────────────────────────────────────────────
def _first(d: dict, *keys: str) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def _dec(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None


def _amount(v: Any) -> Decimal | None:
    """A money field. Gift cards send a number, bills send ``{"raw": 2000, "formatted": ...}``."""
    if isinstance(v, dict):
        return _dec(v.get("raw"))
    return _dec(v)


def _unwrap(body: Any, *keys: str) -> Any:
    """Return the payload: the body itself, or the first present wrapper key
    (``data`` first, then the endpoint-specific keys). Unwraps nested wrappers."""
    for _ in range(3):
        if not isinstance(body, dict):
            return body
        for k in ("data", *keys):
            if k in body and body[k] is not None:
                body = body[k]
                break
        else:
            return body
    return body


def _json_number(v: Decimal) -> int | float:
    return int(v) if v == v.to_integral_value() else float(v)


def _error_code(body: Any) -> str | None:
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            code = err.get("code")
            if isinstance(code, str) and _CODE_RE.match(code):
                return code
    return None


def _parse_country(raw: Any) -> SogoCountry | None:
    if not isinstance(raw, dict):
        return None
    code = _first(raw, "code", "country_code", "iso", "iso2")
    name = _first(raw, "name", "country_name")
    if not code or not name:
        return None
    return SogoCountry(
        code=str(code).upper(),
        name=str(name),
        flag_url=_first(raw, "flag_url", "flag", "country_flag_url"),
    )


def _logo(raw: dict) -> str | None:
    """A single logo URL. The Sogo sandbox sends ``logo_urls`` as a list."""
    logo = _first(raw, "logo", "logo_url", "image", "image_url")
    if logo is None:
        urls = raw.get("logo_urls")
        if isinstance(urls, list):
            logo = next((u for u in urls if isinstance(u, str) and u), None)
    return logo if isinstance(logo, str) and logo else None


def _redeem_text(raw: dict) -> str | None:
    """Plain redeem text. The Sogo sandbox sends ``redeem_instruction`` as an
    object with ``concise`` (always) and ``verbose`` (sometimes, long legal
    terms); the short one is what the app shows."""
    text = _first(raw, "redeem_instructions", "redemption_instructions", "instructions")
    if text is None:
        obj = raw.get("redeem_instruction")
        if isinstance(obj, dict):
            text = _first(obj, "concise", "verbose")
        elif isinstance(obj, str):
            text = obj
    return text if isinstance(text, str) and text.strip() else None


def _parse_product(raw: Any) -> SogoProduct | None:
    if not isinstance(raw, dict):
        log.warning("sogo product skipped: item is not an object")
        return None

    def skip(key: str) -> None:
        log.warning("sogo product skipped: missing key %s", key)

    pid = _first(raw, "id", "product_id")
    if pid is None:
        return skip("id") or None
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return skip("id") or None
    name = _first(raw, "name", "product_name")
    if not name:
        return skip("name") or None
    brand = _first(raw, "brand", "brand_name")
    if isinstance(brand, dict):
        brand = brand.get("name")
    if not brand:
        return skip("brand") or None
    country = _first(raw, "country_code")
    if country is None and isinstance(raw.get("country"), dict):
        country = raw["country"].get("code")
    if not country:
        return skip("country_code") or None
    currency = _first(raw, "currency", "recipient_currency", "currency_code")
    if not currency:
        return skip("currency") or None

    fixed_raw = _first(raw, "fixed_amounts", "denominations", "fixed_recipient_denominations")
    fixed = [d for d in (_dec(x) for x in (fixed_raw or [])) if d is not None]
    min_a = _dec(_first(raw, "min_amount", "min", "min_recipient_denomination"))
    max_a = _dec(_first(raw, "max_amount", "max", "max_recipient_denomination"))
    if fixed:
        dtype = "fixed"
    elif min_a is not None and max_a is not None:
        dtype = "range"
    else:
        return skip("denominations") or None
    return SogoProduct(
        id=pid,
        name=str(name),
        brand=str(brand),
        country_code=str(country).upper(),
        currency=str(currency).upper(),
        logo_url=_logo(raw),
        denomination_type=dtype,
        fixed_amounts=fixed if dtype == "fixed" else [],
        min_amount=min_a if dtype == "range" else None,
        max_amount=max_a if dtype == "range" else None,
        redeem_instructions=_redeem_text(raw),
    )


def _parse_transaction(body: Any) -> SogoTransaction:
    raw = _unwrap(body, "transaction")
    if isinstance(raw, dict) and isinstance(raw.get("transaction"), dict):
        raw = raw["transaction"]
    if not isinstance(raw, dict):
        raise SogoTemporaryError("unreadable_response", 200)
    status = raw.get("status")
    if isinstance(status, dict):
        status = status.get("value")
    reference = _first(raw, "reference")
    if not reference or status not in _STATUSES:
        # A 2xx we cannot read proves nothing about the outcome.
        raise SogoTemporaryError("unreadable_response", 200)
    codes = raw.get("gift_card_codes")
    cards = raw.get("epin_cards")
    amount = _amount(_first(raw, "amount_ngn", "total_amount_ngn", "amount"))
    return SogoTransaction(
        reference=str(reference),
        idempotency_key=_first(raw, "idempotency_key"),
        status=status,
        amount_ngn=amount,
        failure_reason=_first(raw, "failure_reason"),
        gift_card_codes=[c for c in codes if isinstance(c, dict)]
        if isinstance(codes, list)
        else [],
        # Bills only: ``amount`` is the discounted debit, i.e. our cost.
        provider_cost=_amount(raw.get("amount")) if isinstance(raw.get("amount"), dict) else None,
        epin_cards=[c for c in cards if isinstance(c, dict)] if isinstance(cards, list) else [],
    )


_EPIN_NETWORKS = {"mtn", "glo", "airtel", "t2mobile"}
_MAX_IMAGE_BYTES = 8 * 1024 * 1024
_IMAGE_TYPES = frozenset({"image/webp", "image/png", "image/jpeg"})  # never svg: active content
_DATA_URI = re.compile(r"^data:(image/[a-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$", re.IGNORECASE)


def _parse_epin_stock(body: Any) -> SogoEpinStock:
    """``stock`` is ``{NETWORK: {"100": 45, ...}}``; the OpenAPI file also shows a
    list form (``[{"denomination": 100, "available": 45}]``): accept both."""
    raw = _unwrap(body, "stock")
    meta = (
        body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else body
    )
    if isinstance(raw, dict) and isinstance(raw.get("stock"), dict):
        raw = raw["stock"]
    if not isinstance(raw, dict):
        raise SogoTemporaryError("unreadable_response", 200)
    stock: dict[str, dict[int, int]] = {}
    for network, rows in raw.items():
        per: dict[int, int] = {}
        if isinstance(rows, dict):
            pairs = rows.items()
        elif isinstance(rows, list):
            pairs = (
                (
                    r.get("denomination") or r.get("value"),
                    _first(r, "available", "count", "quantity", "stock"),
                )
                for r in rows
                if isinstance(r, dict)
            )
        else:
            continue
        for denom, count in pairs:
            try:
                per[int(denom)] = max(int(count), 0)
            except (TypeError, ValueError):
                continue
        stock[str(network).upper()] = per
    if not stock:
        # Nothing parsed: that proves nothing about stock, so do not report "empty".
        raise SogoTemporaryError("unreadable_response", 200)
    size = meta.get("pack_size") if isinstance(meta, dict) else None
    cap = meta.get("max_packs_per_transaction") if isinstance(meta, dict) else None
    return SogoEpinStock(
        stock=stock,
        pack_size=int(size) if isinstance(size, int) else 10,
        max_packs=int(cap) if isinstance(cap, int) else 5,
    )


def decode_data_uri(uri: str) -> tuple[str, bytes] | None:
    """``data:image/webp;base64,...`` to ``(content_type, bytes)``; None if it is
    not an inline image or is too large. Never logs the payload."""
    import base64
    import binascii

    m = _DATA_URI.match(uri.strip()) if isinstance(uri, str) else None
    if m is None:
        return None
    try:
        data = base64.b64decode(re.sub(r"\s", "", m.group(2)), validate=True)
    except (binascii.Error, ValueError):
        return None
    if not data or len(data) > _MAX_IMAGE_BYTES:
        return None
    ctype = m.group(1).lower()
    return (ctype, data) if ctype in _IMAGE_TYPES else None


def _parse_bet_account(body: Any) -> SogoBetAccount:
    """Two documented verify shapes: ``validation{name, username,
    account_identifier, provider, provider_label, min_payable_amount}`` and a
    sandbox one with ``account_id``, ``account_name`` and ``is_valid``."""
    raw = body.get("validation") if isinstance(body, dict) else None
    if not isinstance(raw, dict):
        raw = _unwrap(body)
    if not isinstance(raw, dict):
        raise SogoTemporaryError("unreadable_response", 200)
    if raw.get("is_valid") is False:
        raise SogoPermanentError("invalid_account", 422)
    name = _first(raw, "name", "account_name", "username")
    ident = _first(raw, "account_identifier", "account_id")
    if not name or not ident:
        raise SogoTemporaryError("unreadable_response", 200)
    return SogoBetAccount(
        name=str(name),
        username=_first(raw, "username"),
        account_identifier=str(ident),
        provider=str(_first(raw, "provider") or ""),
        provider_label=_first(raw, "provider_label", "label"),
        min_payable_amount=_amount(_first(raw, "min_payable_amount", "min_amount")),
    )


class SogoClient:
    def __init__(self) -> None:
        self._base = settings.SOGO_BASE_URL.rstrip("/")
        self._key = settings.SOGO_SECRET_KEY or ""
        # Bills may use a separate key; today the same key carries both scopes.
        self._bills_key = settings.SOGO_BILLS_SECRET_KEY or self._key

    # ── public API ───────────────────────────────────────────────────────
    async def list_countries(self) -> list[SogoCountry]:
        body = await self._get("/gift-cards/buy/countries")
        items = _unwrap(body, "countries")
        if not isinstance(items, list):
            raise SogoTemporaryError("unreadable_response", 200)
        return [c for c in (_parse_country(i) for i in items) if c is not None]

    async def list_products(
        self, *, country_code: str | None = None, search: str | None = None
    ) -> list[SogoProduct]:
        params: dict[str, str] = {}
        if country_code:
            params["country_code"] = country_code
        if search:
            params["search"] = search
        body = await self._get("/gift-cards/buy/products", params=params)
        items = _unwrap(body, "products")
        if not isinstance(items, list):
            raise SogoTemporaryError("unreadable_response", 200)
        return [p for p in (_parse_product(i) for i in items) if p is not None]

    async def calculate(self, *, product_id: int, amount: Decimal, quantity: int) -> SogoQuote:
        body = await self._post(
            "/gift-cards/buy/calculate",
            {
                "product_id": product_id,
                "amount": _json_number(amount),
                "quantity": quantity,
            },
            timeout=_READ_TIMEOUT,
        )
        raw = _unwrap(body)
        price = (
            _dec(_first(raw, "exact_unit_price_ngn", "unit_price_ngn"))
            if isinstance(raw, dict)
            else None
        )
        if price is None:
            raise SogoTemporaryError("unreadable_response", 200)
        return SogoQuote(
            product_id=product_id, amount=amount, quantity=quantity, unit_price_ngn=price
        )

    async def buy(
        self,
        *,
        product_id: int,
        amount: Decimal,
        quantity: int,
        expected_amount_ngn: Decimal,
        idempotency_key: str,
    ) -> SogoTransaction:
        body = await self._post(
            "/gift-cards/buy",
            {
                "product_id": product_id,
                "amount": _json_number(amount),
                "quantity": quantity,
                "expected_amount_ngn": _json_number(expected_amount_ngn),
            },
            timeout=_BUY_TIMEOUT,
            idempotency_key=idempotency_key,
        )
        return _parse_transaction(body)

    async def get_transaction(self, reference_or_key: str) -> SogoTransaction:
        body = await self._get(f"/transactions/{reference_or_key}", timeout=_READ_TIMEOUT)
        return _parse_transaction(body)

    # ── bills (betting) ──────────────────────────────────────────────────
    async def get_bill_transaction(self, ref_or_key: str, *, by_key: bool) -> SogoTransaction:
        """A bills transaction by Sogo reference, or by OUR idempotency key (the
        lost-response lookup: ``?type=bill_payment``, 404 means never created)."""
        params = {"type": "bill_payment"} if by_key else None
        body = await self._get(
            f"/transactions/{ref_or_key}", params=params, timeout=_READ_TIMEOUT, bills=True
        )
        return _parse_transaction(body)

    async def bet_verify_account(self, *, provider: str, account_id: str) -> SogoBetAccount:
        body = await self._post(
            "/bills/bet-funding/verify-account",
            {"provider": provider, "account_id": account_id},
            timeout=_READ_TIMEOUT,
            bills=True,
        )
        return _parse_bet_account(body)

    async def bet_fund(
        self, *, provider: str, account_id: str, amount: Decimal, idempotency_key: str
    ) -> SogoTransaction:
        body = await self._post(
            "/bills/bet-funding",
            {"provider": provider, "account_id": account_id, "amount": _json_number(amount)},
            timeout=_BUY_TIMEOUT,
            idempotency_key=idempotency_key,
            bills=True,
        )
        return _parse_transaction(body)

    async def epin_stock(self) -> SogoEpinStock:
        body = await self._get("/bills/epin-stock", timeout=_READ_TIMEOUT, bills=True)
        return _parse_epin_stock(body)

    async def epin_buy(
        self, *, network: str, denomination: int, quantity: int, idempotency_key: str
    ) -> SogoTransaction:
        if network not in _EPIN_NETWORKS:
            raise SogoPermanentError("invalid_network", 422)
        body = await self._post(
            "/bills/epin",
            {"network": network, "denomination": denomination, "quantity": quantity},
            timeout=_BUY_TIMEOUT,
            idempotency_key=idempotency_key,
            bills=True,
        )
        return _parse_transaction(body)

    async def epin_image(self, card: dict) -> tuple[str, bytes] | None:
        """The image bytes of one pack: the inline data URI when Sogo sent one,
        otherwise ``download_url`` fetched with our key. The key only ever goes
        to the Sogo host. None when neither works (the caller retries later)."""
        inline = card.get("image_url")
        if isinstance(inline, str):
            decoded = decode_data_uri(inline)
            if decoded is not None:
                return decoded
        url = self._own_url(card.get("download_url"))
        if url is None:
            return None
        try:
            r = await _http().get(url, headers=self._headers(bills=True), timeout=_BUY_TIMEOUT)
        except httpx.TransportError as exc:
            raise SogoTemporaryError(type(exc).__name__, 0) from None
        if r.status_code == 404:
            raise SogoNotFound(None, 404)
        if not (200 <= r.status_code < 300):
            raise SogoTemporaryError(None, r.status_code)
        data = r.content
        ctype = r.headers.get("content-type", "image/webp").split(";")[0].strip().lower()
        if not data or len(data) > _MAX_IMAGE_BYTES or ctype not in _IMAGE_TYPES:
            return None
        return ctype, data

    def _own_url(self, value: Any) -> str | None:
        """Absolute urls must be on the configured Sogo host; a relative path
        (with or without the ``/v1`` prefix) is joined to the base url."""
        from urllib.parse import urlparse

        if not isinstance(value, str) or not value:
            return None
        base = urlparse(self._base)
        if value.startswith(("http://", "https://")):
            u = urlparse(value)
            return value if (u.scheme, u.netloc) == (base.scheme, base.netloc) else None
        if not value.startswith("/") or value.startswith("//"):
            return None
        prefix = base.path.rstrip("/")
        path = value[len(prefix) :] if prefix and value.startswith(prefix + "/") else value
        return f"{self._base}{path}"

    async def discount_rates(self) -> dict:
        body = await self._get("/bills/discount-rates", timeout=_READ_TIMEOUT, bills=True)
        data = _unwrap(body)
        return data if isinstance(data, dict) else {}

    # ── transport ────────────────────────────────────────────────────────
    def _headers(
        self, idempotency_key: str | None = None, *, bills: bool = False
    ) -> dict[str, str]:
        h = {
            "Authorization": f"Bearer {self._bills_key if bills else self._key}",
            "Content-Type": "application/json",
        }
        if idempotency_key:
            h["Idempotency-Key"] = idempotency_key
        return h

    async def _get(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        timeout: float = _READ_TIMEOUT,
        bills: bool = False,
    ) -> Any:
        try:
            r = await _http().get(
                f"{self._base}{path}",
                params=params,
                headers=self._headers(bills=bills),
                timeout=timeout,
            )
        except httpx.TransportError as exc:
            raise SogoTemporaryError(type(exc).__name__, 0) from None
        return self._handle(r)

    async def _post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        timeout: float,
        idempotency_key: str | None = None,
        bills: bool = False,
    ) -> Any:
        try:
            r = await _http().post(
                f"{self._base}{path}",
                json=payload,
                headers=self._headers(idempotency_key, bills=bills),
                timeout=timeout,
            )
        except httpx.TransportError as exc:
            raise SogoTemporaryError(type(exc).__name__, 0) from None
        return self._handle(r)

    @staticmethod
    def _handle(r: httpx.Response) -> Any:
        status = r.status_code
        if 200 <= status < 300:
            try:
                return r.json()
            except ValueError:
                raise SogoTemporaryError("non_json_response", status) from None
        try:
            code = _error_code(r.json())
        except ValueError:
            code = None
        if status == 404:
            raise SogoNotFound(code, status)
        if status in (400, 401, 403, 422):
            raise SogoPermanentError(code, status)
        # 409 in progress, 429, 5xx and anything unexpected: outcome not settled.
        raise SogoTemporaryError(code, status)
