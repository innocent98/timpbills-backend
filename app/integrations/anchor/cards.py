"""Anchor card API: the ``AnchorCardApi`` interface and the real client.

Built from Anchor's seven card pages (create-card, manage-cards, card-transfers,
card-payments, card-payments-2, card-payment-events, cards-overview), re-read
2026-12-10. There is no card sandbox yet (question A2), so the parsers accept
every spelling the docs use and Task C11's probe settles each one:

- create answers 200 or 201 (doc text versus example);
- the state is ``status`` on create and ``cardStatus`` on manage;
- cancel is written ``DEL``; we send ``DELETE``;
- card transfer amount units are not documented (question A6): one pair of
  functions converts, ``card_amount_to_wire`` and ``card_amount_from_wire``.

Rules shared with ``AnchorClient``: POSTs are never retried (a retried create
or transfer could duplicate), GETs retry on 502/503/504 and timeouts, and no
request or response body, key or reveal token is ever logged. Card numbers
never reach this module: ``GET /cards/details`` is called by the app, never by
us (decision C7).
"""

from __future__ import annotations

from typing import Any, Protocol
from urllib.parse import quote

from app.core.config import settings
from app.integrations.anchor.client import AnchorClient
from app.integrations.anchor.errors import AnchorError, AnchorUnavailable
from app.integrations.anchor.schemas import (
    AnchorCard,
    CardPayment,
    CardTransferDirection,
    CardTransferResult,
    RevealToken,
    redact_digits,
)

# Question A6: the docs do not say whether card transfer ``amount`` is kobo or
# naira. Deposit account transfers are kobo (sandbox captures) and card payment
# amounts are documented as minor units, so we send minor units. Change it here
# and only here; ``test_amount_units_pinned`` pins it.
CARD_TRANSFER_AMOUNT_UNIT = "minor"

_TRANSFER_STATUSES = {"PENDING": "PENDING", "COMPLETED": "COMPLETED", "FAILED": "FAILED"}
# A masked PAN shows at most the BIN (6) and last 4: 10 digits. More digits
# than that is a full number and is dropped, never stored (decision C7).
_MAX_MASKED_DIGITS = 10
_DETAILS_PATH = "/api/v1/cards/details"


def card_amount_to_wire(amount_kobo: int) -> int:
    """Our integer kobo to Anchor's card transfer ``amount``."""
    if isinstance(amount_kobo, bool) or not isinstance(amount_kobo, int) or amount_kobo <= 0:
        raise ValueError("amount_kobo must be a positive int")
    return amount_kobo


def card_amount_from_wire(amount: Any) -> int | None:
    """Anchor's card transfer ``amount`` to integer kobo; None when unreadable."""
    if isinstance(amount, bool) or not isinstance(amount, int):
        return None
    return amount


class AnchorCardApi(Protocol):
    """What the card services need. ``AnchorCardClient`` and the fake both
    implement it."""

    async def create_card(
        self, customer_id: str, deposit_account_id: str, product_name: str, description: str
    ) -> AnchorCard: ...

    async def get_card(self, card_id: str) -> AnchorCard | None: ...

    async def find_card_by_description(
        self, customer_id: str, description: str
    ) -> AnchorCard | None: ...

    async def freeze_card(self, card_id: str) -> AnchorCard: ...

    async def unfreeze_card(self, card_id: str) -> AnchorCard: ...

    async def cancel_card(self, card_id: str) -> None: ...

    async def create_reveal_token(self, card_id: str) -> RevealToken: ...

    async def create_card_transfer(
        self,
        direction: CardTransferDirection,
        card_id: str,
        deposit_account_id: str,
        amount_kobo: int,
        reference: str,
    ) -> CardTransferResult: ...

    async def get_card_transfer(self, transfer_id: str) -> CardTransferResult | None: ...

    async def get_card_transfer_by_reference(self, reference: str) -> CardTransferResult | None: ...

    async def get_card_payment(self, payment_id: str) -> CardPayment | None: ...

    async def list_card_payments(self, card_id: str, *, size: int = 20) -> list[CardPayment]: ...

    def card_details_url(self) -> str: ...


# ── parsing ──────────────────────────────────────────────────────────────


def _unreadable() -> AnchorUnavailable:
    # A 2xx we cannot read proves nothing about the outcome.
    return AnchorUnavailable(200, "unreadable_response")


def _data_attrs(body: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    data = body.get("data") if isinstance(body, dict) else None
    attrs = data.get("attributes") if isinstance(data, dict) else None
    if not isinstance(data, dict) or not isinstance(attrs, dict) or not data.get("id"):
        raise _unreadable()
    return data, attrs


def _rel(rels: Any, *names: str) -> str | None:
    if not isinstance(rels, dict):
        return None
    for name in names:
        node = rels.get(name)
        data = node.get("data") if isinstance(node, dict) else None
        if isinstance(data, dict) and data.get("id"):
            return str(data["id"])
    return None


def _rel_type(rels: Any, name: str) -> str | None:
    node = rels.get(name) if isinstance(rels, dict) else None
    data = node.get("data") if isinstance(node, dict) else None
    kind = data.get("type") if isinstance(data, dict) else None
    return kind if isinstance(kind, str) else None


def _str(attrs: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        val = attrs.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _int(val: Any) -> int | None:
    if isinstance(val, bool) or not isinstance(val, int):
        return None
    return val


def _safe_masked_pan(val: str | None) -> str | None:
    if val is None:
        return None
    if sum(ch.isdigit() for ch in val) > _MAX_MASKED_DIGITS:
        return None  # looks like a full card number: never keep it
    return val


def _safe_last4(val: str | None) -> str | None:
    if val is None or len(val) != 4 or not val.isdigit():
        return None
    return val


def parse_card(body: Any) -> AnchorCard:
    data, attrs = _data_attrs(body)
    status = _str(attrs, "cardStatus", "status")
    if status is None:
        raise _unreadable()
    balance = attrs.get("balance")
    balance = balance if isinstance(balance, dict) else {}
    masked = _safe_masked_pan(_str(attrs, "maskedPan"))
    last4 = _safe_last4(_str(attrs, "last4"))
    if last4 is None and masked:
        tail = masked[-4:]
        last4 = tail if tail.isdigit() else None
    rels = data.get("relationships")
    return AnchorCard(
        id=str(data["id"]),
        status=status.upper(),
        description=_str(attrs, "description"),
        currency=_str(attrs, "currency"),
        product_name=_str(attrs, "productName"),
        last4=last4,
        masked_pan=masked,
        available_kobo=_int(balance.get("available")),
        ledger_kobo=_int(balance.get("ledger")),
        customer_id=_rel(rels, "customer"),
        account_id=_rel(rels, "account"),
    )


def parse_card_transfer(body: Any) -> CardTransferResult:
    data, attrs = _data_attrs(body)
    status = _TRANSFER_STATUSES.get(str(attrs.get("status") or "").upper())
    reference = _str(attrs, "reference", "customerReference")
    amount = card_amount_from_wire(attrs.get("amount"))
    if status is None or reference is None or amount is None:
        raise _unreadable()
    rels = data.get("relationships")
    source_type = (_rel_type(rels, "source") or "").lower()
    direction: CardTransferDirection | None = None
    if source_type == "card":
        direction = "unfund"
    elif source_type:
        direction = "fund"
    card_id = _rel(rels, "card")
    if card_id is None:
        side = "source" if direction == "unfund" else "destination"
        card_id = _rel(rels, side) if direction else None
    reason = _str(attrs, "failureReason")
    return CardTransferResult(
        id=str(data["id"]),
        reference=reference,
        status=status,  # type: ignore[arg-type]
        direction=direction,
        amount_kobo=amount,
        failure_reason=redact_digits(reason) if reason else None,
        card_id=card_id,
    )


def parse_card_payment(item: Any) -> CardPayment:
    """Reads a GET body (``{"data": {...}}``) or one list item (``{id, attributes}``)."""
    if not isinstance(item, dict):
        raise _unreadable()
    data, attrs = _data_attrs({"data": item} if "attributes" in item else item)
    status = _str(attrs, "status")
    amount = _int(attrs.get("amount"))
    if status is None or amount is None:
        raise _unreadable()
    merchant = attrs.get("merchant")
    merchant = merchant if isinstance(merchant, dict) else {}
    decline = _str(attrs, "declineReason")
    return CardPayment(
        id=str(data["id"]),
        card_id=_rel(data.get("relationships"), "card"),
        status=status.upper(),
        currency=_str(attrs, "currency"),
        amount_kobo=amount,
        settled_kobo=_int(attrs.get("settledAmount", attrs.get("amountSettled"))),
        refunded_kobo=_int(attrs.get("refundedAmount", attrs.get("amountRefunded"))),
        reversed_kobo=_int(attrs.get("reversedAmount", attrs.get("amountReversed"))),
        merchant_name=_str(merchant, "name"),
        merchant_category_code=_str(merchant, "categoryCode", "mcc"),
        merchant_country=_str(merchant, "country"),
        decline_reason=redact_digits(decline) if decline else None,
        transaction_date=_str(attrs, "transactionDate", "createdAt"),
    )


def parse_reveal_token(body: Any) -> RevealToken:
    data = body.get("data") if isinstance(body, dict) else None
    src = data.get("attributes") if isinstance(data, dict) else None
    if not isinstance(src, dict):
        src = data if isinstance(data, dict) else {}
    token = _str(src, "token", "revealToken", "accessToken")
    if token is None:
        raise _unreadable()
    return RevealToken(
        token=token,
        expires_at=_str(src, "expiresAt"),
        expires_in_seconds=_int(src.get("expiresInSeconds")),
    )


def _is_missing(exc: AnchorError) -> bool:
    return exc.status == 404 and not isinstance(exc, AnchorUnavailable)


# ── the real client ──────────────────────────────────────────────────────


def _relationship_owner(item: dict) -> str | None:
    """The customer id a listed card names, if it names one."""
    rels = item.get("relationships")
    rel = rels.get("customer") if isinstance(rels, dict) else None
    inner = rel.get("data") if isinstance(rel, dict) else None
    rid = inner.get("id") if isinstance(inner, dict) else None
    return rid if isinstance(rid, str) and rid else None


class AnchorCardClient(AnchorClient):
    """``AnchorClient`` plus the card endpoints. Same host, key and transport."""

    def __repr__(self) -> str:
        return f"AnchorCardClient(base={self._base!r})"

    def card_details_url(self) -> str:
        """Where the app fetches card details with a reveal token (decision C7).
        The docs put it on a second host (``apiv2``); falls back to ours."""
        base = (settings.ANCHOR_CARDS_BASE_URL or settings.ANCHOR_BASE_URL).rstrip("/")
        return f"{base}{_DETAILS_PATH}"

    async def create_card(
        self, customer_id: str, deposit_account_id: str, product_name: str, description: str
    ) -> AnchorCard:
        """``POST /cards``. ``description`` is our ``tb:<card uuid>``, never personal
        data. A 4xx raises ``AnchorError`` (refused, the fee is refunded); a
        timeout or 5xx raises ``AnchorUnavailable`` (look it up by description
        before trying again)."""
        payload = {
            "data": {
                "type": "Card",
                "attributes": {"productName": product_name, "description": description},
                "relationships": {
                    "customer": {"data": {"id": customer_id, "type": "IndividualCustomer"}},
                    "account": {"data": {"id": deposit_account_id, "type": "DepositAccount"}},
                },
            }
        }
        return parse_card(await self._request("POST", "/api/v1/cards", json=payload))

    async def get_card(self, card_id: str) -> AnchorCard | None:
        try:
            body = await self._request("GET", f"/api/v1/cards/{quote(card_id, safe='')}")
        except AnchorError as exc:
            if _is_missing(exc):
                return None
            raise
        return parse_card(body)

    async def find_card_by_description(
        self, customer_id: str, description: str
    ) -> AnchorCard | None:
        """Find a card a timed out create may have made. A list endpoint is not
        documented; we try ``GET /cards?customerId=`` and treat a 404 or 405 as
        "cannot tell" (``AnchorUnavailable``), so the caller never assumes the
        card does not exist. Task C11 confirms the path."""
        path = f"/api/v1/cards?customerId={quote(customer_id, safe='')}"
        try:
            body = await self._request("GET", path)
        except AnchorError as exc:
            if not isinstance(exc, AnchorUnavailable) and exc.status in (404, 405):
                raise AnchorUnavailable(exc.status, "card_list_unsupported") from None
            raise
        items = body.get("data")
        if not isinstance(items, list):
            raise _unreadable()
        found = None
        for item in items:
            if not isinstance(item, dict):
                continue
            owner = _relationship_owner(item)
            if owner is not None and owner != customer_id:
                # The filter was ignored: this list cannot prove "no card".
                raise AnchorUnavailable(200, "card_list_unfiltered")
            attrs = item.get("attributes")
            if isinstance(attrs, dict) and attrs.get("description") == description:
                found = parse_card({"data": item})
        if found is not None:
            return found
        links = body.get("links")
        if isinstance(links, dict) and links.get("next"):
            # Only one page was read: the card may be on the next one.
            raise AnchorUnavailable(200, "card_list_partial")
        return None

    async def freeze_card(self, card_id: str) -> AnchorCard:
        body = await self._request("POST", f"/api/v1/cards/{quote(card_id, safe='')}/freeze")
        return self._merge_status(card_id, body)

    async def unfreeze_card(self, card_id: str) -> AnchorCard:
        """ "Not every frozen card is eligible": the caller checks the returned
        status rather than assuming ACTIVE."""
        body = await self._request("POST", f"/api/v1/cards/{quote(card_id, safe='')}/unfreeze")
        return self._merge_status(card_id, body)

    async def cancel_card(self, card_id: str) -> None:
        """``DEL /cards/:id`` in the docs; we send ``DELETE``. A 404 means it is
        already gone, which is the outcome we wanted."""
        try:
            await self._request("DELETE", f"/api/v1/cards/{quote(card_id, safe='')}")
        except AnchorError as exc:
            if _is_missing(exc):
                return
            # A 2xx with no JSON body (204 No Content) is a success.
            if isinstance(exc, AnchorUnavailable) and 200 <= exc.status < 300:
                return
            raise

    async def create_reveal_token(self, card_id: str) -> RevealToken:
        body = await self._request("POST", f"/api/v1/cards/{quote(card_id, safe='')}/reveal-token")
        return parse_reveal_token(body)

    async def create_card_transfer(
        self,
        direction: CardTransferDirection,
        card_id: str,
        deposit_account_id: str,
        amount_kobo: int,
        reference: str,
    ) -> CardTransferResult:
        """Fund (deposit account to card) or unfund (card to deposit account).
        Never retried: a duplicate would move money twice. On a timeout the
        caller looks the transfer up by ``reference``."""
        account = {"data": {"id": deposit_account_id, "type": "DepositAccount"}}
        card = {"data": {"id": card_id, "type": "Card"}}
        amount = card_amount_to_wire(amount_kobo)
        if direction == "fund":
            attrs: dict[str, Any] = {"amount": amount, "reference": reference, "currency": "NGN"}
            rels = {"source": account, "destination": card}
        elif direction == "unfund":
            attrs = {
                "amount": amount,
                "reference": reference,
                "customerReference": reference,
                "description": "Card to balance",
            }
            rels = {"source": card, "destination": account}
        else:
            raise ValueError("direction must be fund or unfund")
        payload = {"data": {"type": "CardTransfer", "attributes": attrs, "relationships": rels}}
        result = parse_card_transfer(
            await self._request("POST", "/api/v1/card-transfers", json=payload)
        )
        if result.direction is None:
            result = result.model_copy(update={"direction": direction})
        return result

    async def get_card_transfer(self, transfer_id: str) -> CardTransferResult | None:
        try:
            body = await self._request(
                "GET", f"/api/v1/card-transfers/{quote(transfer_id, safe='')}"
            )
        except AnchorError as exc:
            if _is_missing(exc):
                return None
            raise
        return parse_card_transfer(body)

    async def get_card_transfer_by_reference(self, reference: str) -> CardTransferResult | None:
        """Not documented for card transfers; follows the book transfer
        ``by-reference`` path. Task C11 confirms it."""
        try:
            body = await self._request(
                "GET", f"/api/v1/card-transfers/by-reference/{quote(reference, safe='')}"
            )
        except AnchorError as exc:
            if _is_missing(exc):
                return None
            raise
        return parse_card_transfer(body)

    async def get_card_payment(self, payment_id: str) -> CardPayment | None:
        try:
            body = await self._request("GET", f"/api/v1/card-payments/{quote(payment_id, safe='')}")
        except AnchorError as exc:
            if _is_missing(exc):
                return None
            raise
        return parse_card_payment(body)

    async def list_card_payments(self, card_id: str, *, size: int = 20) -> list[CardPayment]:
        path = f"/api/v1/card-payments?cardId={quote(card_id, safe='')}&size={int(size)}"
        body = await self._request("GET", path)
        items = body.get("data")
        if not isinstance(items, list):
            raise _unreadable()
        return [parse_card_payment(item) for item in items if isinstance(item, dict)]

    @staticmethod
    def _merge_status(card_id: str, body: Any) -> AnchorCard:
        """Freeze and unfreeze answer ``cardStatus`` and may omit the id."""
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, dict) and not data.get("id"):
            body = {**body, "data": {**data, "id": card_id}}
        return parse_card(body)
