"""Anchor's business customer API: the interface and the real client (Task B2).

Business plan 4.5. ``AnchorBusinessApi`` is what the services call; two
implementations exist:

* ``AnchorBusinessClient``: real HTTP, on ``AnchorClient``'s transport (same
  rules: POSTs never retried, GETs retry on 502/503/504, no body or key logged).
  Freeze, unfreeze and the deposit account list are inherited unchanged.
* ``FakeAnchorBusinessClient`` (``fake_business.py``): every KYB outcome,
  scripted by a marker in the business description.

``select_anchor_business_client`` picks one from ``business_anchor_mode``
(``app/services/business_settings.py``), which is ``fake`` unless the env
allows more. A real client also refuses a host that does not match its mode,
so ``sandbox`` can never talk to the live host or the reverse.

Anchor may echo an officer's BVN or ID number in an error; every error from
this module has runs of 10 or more digits redacted before it leaves.
"""

from __future__ import annotations

from collections.abc import Awaitable
from datetime import date
from decimal import Decimal
from typing import Any, Literal, Protocol, TypeVar
from urllib.parse import quote, urlparse

import httpx
from sqlalchemy.orm import Session

from app.integrations.anchor import client as _transport
from app.integrations.anchor.business_schemas import (
    AnchorOfficer,
    BusinessCustomer,
    BusinessDepositAccount,
    BusinessInput,
    CustomerDocument,
    KybStarted,
    OfficerInput,
    RequiredDocument,
    from_anchor_industry,
    normalize_kyb_status,
    to_anchor_industry,
    to_anchor_phone,
)
from app.integrations.anchor.client import AnchorClient
from app.integrations.anchor.errors import AnchorError, AnchorUnavailable
from app.integrations.anchor.schemas import (
    AccountNumber,
    Balance,
    DepositAccount,
    TransferResult,
    redact_digits,
)

T = TypeVar("T")
AnchorBusinessMode = Literal["sandbox", "live"]


class AnchorBusinessMisconfigured(RuntimeError):
    """The Anchor host does not match the business client mode."""


class AnchorBusinessApi(Protocol):
    async def create_business_customer(self, business: BusinessInput) -> BusinessCustomer: ...
    async def get_business_customer(self, customer_id: str) -> BusinessCustomer: ...
    async def add_officer(self, customer_id: str, officer: OfficerInput) -> AnchorOfficer: ...
    async def update_officer(
        self, customer_id: str, officer_id: str, officer: OfficerInput
    ) -> None: ...
    async def remove_officer(self, customer_id: str, officer_id: str) -> None: ...
    async def list_required_documents(
        self, registration_type: str, registration_date: date
    ) -> list[RequiredDocument]: ...
    async def list_customer_documents(self, customer_id: str) -> list[CustomerDocument]: ...
    async def upload_document(
        self,
        customer_id: str,
        document_id: str,
        *,
        file: bytes | None = None,
        file_name: str | None = None,
        mime: str | None = None,
        text: str | None = None,
    ) -> None: ...
    async def start_kyb(self, customer_id: str) -> KybStarted: ...
    async def create_current_account(self, customer_id: str) -> BusinessDepositAccount: ...
    async def list_customer_deposit_accounts(self, customer_id: str) -> list[DepositAccount]: ...
    # Task B7: inherited from ``AnchorClient`` on the real client.
    async def get_account_numbers(self, deposit_account_id: str) -> list[AccountNumber]: ...
    async def get_balance(self, account_id: str) -> Balance: ...
    # Task B8 (merchant QR): a payer's book transfer into the business account.
    # Inherited from ``AnchorClient`` on the real client; the fake keeps its own.
    async def create_book_transfer(
        self,
        *,
        source_account_id: str,
        destination_account_id: str,
        amount_kobo: int,
        reference: str,
        reason: str,
    ) -> TransferResult: ...
    async def get_transfer_by_reference(self, reference: str) -> TransferResult | None: ...
    async def get_transfer(self, transfer_id: str) -> TransferResult | None: ...
    async def freeze_account(
        self, deposit_account_id: str, reason: str, *, freeze_reason: str = "OTHER"
    ) -> bool: ...
    async def unfreeze_account(self, deposit_account_id: str) -> None: ...
    async def get_account_freeze(self, deposit_account_id: str) -> tuple[bool, str | None]: ...


# ── parsing ────────────────────────────────────────────────────────────────


def _unreadable() -> AnchorUnavailable:
    return AnchorUnavailable(0, "unreadable_response")


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _parse_officer(item: Any, *, fallback_id: Any = None) -> AnchorOfficer:
    """Never reads ``bvn`` or ``idDocumentNumber``: answers carry them in full."""
    attrs = (
        _dict(item.get("attributes"))
        if isinstance(item, dict) and "attributes" in item
        else _dict(item)
    )
    officer_id = _str(attrs.get("officerId")) or _str(fallback_id)
    if officer_id is None:
        raise _unreadable()
    name = _dict(attrs.get("fullName"))
    share = attrs.get("percentOwned", attrs.get("percentageOwned"))
    return AnchorOfficer(
        id=officer_id,
        role=_str(attrs.get("role")),
        first_name=_str(name.get("firstName")),
        last_name=_str(name.get("lastName")),
        # str() first: a float straight into Decimal keeps its binary error.
        percent_owned=Decimal(str(share))
        if isinstance(share, int | float) and not isinstance(share, bool)
        else None,
        verification_status=_str(_dict(attrs.get("verification")).get("status")),
    )


def _parse_customer(body: Any) -> BusinessCustomer:
    data = _dict(_dict(body).get("data"))
    attrs = _dict(data.get("attributes"))
    customer_id = _str(data.get("id"))
    if customer_id is None or not attrs:
        raise _unreadable()
    verification = _dict(attrs.get("verification"))
    raw_status = _str(verification.get("status"))
    detail_obj = _dict(attrs.get("detail")) or _dict(attrs.get("basicDetail"))
    industry = _str(detail_obj.get("industry"))
    officers = [_parse_officer(o) for o in attrs.get("officers") or [] if isinstance(o, dict)]
    required = [
        RequiredDocument(type=t, description=_str(r.get("description")))
        for r in attrs.get("requiredDocuments") or []
        if isinstance(r, dict) and (t := _str(r.get("type")))
    ]
    why = _str(verification.get("reason")) or _str(verification.get("message"))
    return BusinessCustomer(
        id=customer_id,
        kyb_status=normalize_kyb_status(raw_status),
        raw_status=raw_status,
        customer_status=_str(attrs.get("status")),
        industry=from_anchor_industry(industry) if industry else None,
        officers=officers,
        required_documents=required,
        detail=redact_digits(why) if why else None,
    )


def _parse_customer_document(item: Any) -> CustomerDocument:
    attrs = _dict(_dict(item).get("attributes"))
    doc_id = _str(_dict(item).get("id"))
    doc_type = _str(attrs.get("documentType")) or _str(attrs.get("type"))
    if doc_id is None or doc_type is None:
        raise _unreadable()
    return CustomerDocument(
        id=doc_id,
        document_type=doc_type,
        format=_str(attrs.get("format")),
        submitted=attrs.get("submitted") is True,
        verified=attrs.get("verified") is True,
    )


def business_customer_body(b: BusinessInput) -> dict[str, Any]:
    """The create body. Industry is mapped to Anchor's enum here (the edge)."""
    basic: dict[str, Any] = {
        "industry": to_anchor_industry(b.industry),
        "registrationType": b.registration_type,
        "country": "NG",
        "businessName": b.business_name,
        "dateOfRegistration": b.date_of_registration.isoformat(),
        "description": b.description,
    }
    if b.website:
        basic["website"] = b.website
    if b.business_bvn:
        basic["businessBvn"] = b.business_bvn
    return {
        "data": {
            "type": "BusinessCustomer",
            "attributes": {
                "address": {"country": "NG", "state": b.registered_address.state.upper()},
                "basicDetail": basic,
                "contact": {
                    "email": {
                        "general": b.email_general,
                        "support": b.email_support,
                        "dispute": b.email_dispute,
                    },
                    "address": {
                        "main": b.main_address.to_anchor(),
                        "registered": b.registered_address.to_anchor(),
                    },
                    "phoneNumber": to_anchor_phone(b.phone),
                },
                "officers": [o.to_anchor() for o in b.officers],
                "metadata": {"timpbills_business_id": b.ref},
            },
        }
    }


# ── real client ────────────────────────────────────────────────────────────


def _host_is_sandbox(base_url: str) -> bool:
    return "sandbox" in (urlparse(base_url).hostname or "")


class AnchorBusinessClient(AnchorClient):
    def __init__(self, mode: AnchorBusinessMode) -> None:
        super().__init__()
        if mode not in ("sandbox", "live"):
            raise AnchorBusinessMisconfigured("unknown business client mode")
        if _host_is_sandbox(self._base) != (mode == "sandbox"):
            raise AnchorBusinessMisconfigured(
                f"business client mode {mode!r} does not match the Anchor host"
            )
        self.mode = mode

    def __repr__(self) -> str:
        return f"AnchorBusinessClient(mode={self.mode!r}, base={self._base!r})"

    async def _call(self, call: Awaitable[T]) -> T:
        try:
            return await call
        except AnchorError as exc:
            raise type(exc)(exc.status, redact_digits(exc.detail)) from None

    async def create_business_customer(self, business: BusinessInput) -> BusinessCustomer:
        body = business_customer_body(business)
        return _parse_customer(
            await self._call(self._request("POST", "/api/v1/customers", json=body))
        )

    async def get_business_customer(self, customer_id: str) -> BusinessCustomer:
        path = f"/api/v1/customers/{quote(customer_id, safe='')}"
        return _parse_customer(await self._call(self._request("GET", path)))

    async def add_officer(self, customer_id: str, officer: OfficerInput) -> AnchorOfficer:
        body = {"data": {"type": "BusinessOfficer", "attributes": officer.to_anchor()}}
        path = f"/api/v1/businesses/{quote(customer_id, safe='')}/officers"
        answer = await self._call(self._request("POST", path, json=body))
        data = _dict(answer.get("data"))
        return _parse_officer(data, fallback_id=data.get("id"))

    async def update_officer(
        self, customer_id: str, officer_id: str, officer: OfficerInput
    ) -> None:
        body = {"data": {"type": "BusinessOfficer", "attributes": officer.to_anchor()}}
        path = (
            f"/api/v1/businesses/{quote(customer_id, safe='')}"
            f"/officers/{quote(officer_id, safe='')}"
        )
        await self._call(self._request("PATCH", path, json=body))

    async def remove_officer(self, customer_id: str, officer_id: str) -> None:
        path = (
            f"/api/v1/businesses/{quote(customer_id, safe='')}"
            f"/officers/{quote(officer_id, safe='')}"
        )
        await self._call(self._request("DELETE", path))

    async def list_required_documents(
        self, registration_type: str, registration_date: date
    ) -> list[RequiredDocument]:
        path = (
            f"/api/v1/documents?registrationType={quote(registration_type, safe='')}"
            f"&registrationDate={registration_date.isoformat()}"
        )
        rows = (await self._call(self._request("GET", path))).get("data")
        if not isinstance(rows, list):
            raise _unreadable()
        out = []
        for row in rows:
            attrs = _dict(_dict(row).get("attributes"))
            doc_type = _str(attrs.get("type")) or _str(attrs.get("documentType"))
            if doc_type is None:
                raise _unreadable()
            out.append(RequiredDocument(type=doc_type, description=_str(attrs.get("description"))))
        return out

    async def list_customer_documents(self, customer_id: str) -> list[CustomerDocument]:
        path = f"/api/v1/documents/{quote(customer_id, safe='')}"
        rows = (await self._call(self._request("GET", path))).get("data")
        if not isinstance(rows, list):
            raise _unreadable()
        return [_parse_customer_document(r) for r in rows]

    async def upload_document(
        self,
        customer_id: str,
        document_id: str,
        *,
        file: bytes | None = None,
        file_name: str | None = None,
        mime: str | None = None,
        text: str | None = None,
    ) -> None:
        """Multipart ``fileData`` and/or ``textData`` (RC and TIN numbers go in
        ``textData``). A POST: never retried."""
        if file is None and text is None:
            raise ValueError("a document needs a file or a text value")
        parts: dict[str, Any] = {}
        if file is not None:
            parts["fileData"] = (file_name or "document", file, mime or "application/octet-stream")
        if text is not None:
            parts["textData"] = (None, text)  # a plain form field inside the multipart body
        path = (
            f"/api/v1/documents/upload-document/{quote(customer_id, safe='')}"
            f"/{quote(document_id, safe='')}"
        )
        await self._call(self._send_multipart(path, parts))

    async def start_kyb(self, customer_id: str) -> KybStarted:
        path = f"/api/v1/customers/{quote(customer_id, safe='')}/verification/business"
        answer = await self._call(self._request("POST", path))
        attrs = _dict(_dict(answer.get("data")).get("attributes"))
        return KybStarted(message=_str(attrs.get("message")))

    async def create_current_account(self, customer_id: str) -> BusinessDepositAccount:
        body = {
            "data": {
                "type": "DepositAccount",
                "attributes": {"productName": "CURRENT"},
                "relationships": {
                    "customer": {"data": {"type": "BusinessCustomer", "id": customer_id}}
                },
            }
        }
        answer = await self._call(self._request("POST", "/api/v1/accounts", json=body))
        data = _dict(answer.get("data"))
        attrs = _dict(data.get("attributes"))
        account_id = _str(data.get("id"))
        if account_id is None or not attrs:
            raise _unreadable()
        masked = _str(attrs.get("accountNumber"))
        return BusinessDepositAccount(
            id=account_id,
            account_name=_str(attrs.get("accountName")) or "",
            status=_str(attrs.get("status")) or "",
            account_type=_str(attrs.get("type")),
            # Keep only a masked form: anything with more than 4 digits is cut.
            account_number_masked=mask_account_number(masked),
        )

    async def _send_multipart(self, path: str, parts: dict[str, Any]) -> dict[str, Any]:
        try:
            r = await _transport._http().post(
                f"{self._base}{path}",
                files=parts,
                headers={"x-anchor-key": self._key},
                timeout=_transport._TIMEOUT,
            )
        except httpx.TransportError as exc:
            raise AnchorUnavailable(0, type(exc).__name__) from None
        if 200 <= r.status_code < 300:
            try:
                parsed = r.json()
            except ValueError:
                return {}
            return parsed if isinstance(parsed, dict) else {}
        detail = _transport._error_detail(r)
        if r.status_code in _transport._UNAVAILABLE_STATUSES:
            raise AnchorUnavailable(r.status_code, detail)
        raise AnchorError(r.status_code, detail)


def mask_account_number(value: str | None) -> str | None:
    if not value:
        return None
    digits = [c for c in value if c.isdigit()]
    return "******" + "".join(digits[-4:]) if digits else None


# ── selection ──────────────────────────────────────────────────────────────


def select_anchor_business_client(db: Session) -> AnchorBusinessApi:
    """``fake`` unless ``business_anchor_mode`` and the env both allow more."""
    from app.integrations.anchor.fake_business import get_fake_business_anchor
    from app.services.business_settings import anchor_mode

    mode = anchor_mode(db)
    if mode == "fake":
        return get_fake_business_anchor()
    return AnchorBusinessClient(mode)  # type: ignore[arg-type]


__all__ = [
    "AnchorBusinessApi",
    "AnchorBusinessClient",
    "AnchorBusinessMisconfigured",
    "business_customer_body",
    "mask_account_number",
    "select_anchor_business_client",
]
