"""Anchor BaaS HTTP client (async).

Shapes come from the 2026-12-01 sandbox captures. A failed transfer is a
normal TransferResult with status FAILED (HTTP 201), never an exception.
POSTs are never retried here: a retried transfer could double-spend, so the
caller reconciles by reference instead. Only idempotent GETs retry.
The x-anchor-key header and request/response bodies are never logged.
"""

import asyncio
from datetime import date
from typing import Any, Literal
from urllib.parse import quote

import httpx

from app.core.config import settings
from app.core.logger import log
from app.integrations.anchor.errors import (
    AnchorBvnInUse,
    AnchorDuplicateReference,
    AnchorEmailInUse,
    AnchorError,
    AnchorKycAlreadySubmitted,
    AnchorKycRequired,
    AnchorMasterUnfunded,
    AnchorUnavailable,
)
from app.integrations.anchor.schemas import (
    AccountDetail,
    AccountNumber,
    AnchorPayment,
    AnchorTransaction,
    Balance,
    Bank,
    Counterparty,
    Customer,
    CustomerInput,
    DepositAccount,
    InboundTransfer,
    OrgAccount,
    PaymentSettlement,
    TransferResult,
    redact_digits,
)

_TIMEOUT = 20.0
_RETRY_BACKOFFS = (0.5, 1.0, 2.0)
_UNAVAILABLE_STATUSES = (502, 503, 504)
_STATUSES = {"PENDING", "COMPLETED", "FAILED", "REVERSED"}
_KINDS = {"BOOK_TRANSFER": "BOOK", "NIP_TRANSFER": "NIP"}
_REASON_MAX_CHARS = 100  # Task 0: Anchor's `reason` limit
# Sandbox: a bad bank id is 400, unknown records are 404 / 412 "not found".
_ENQUIRY_MISS_STATUSES = (400, 404, 412)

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


# freezeReason values Anchor accepts (sandbox capture 2026-12-09-aml-5b/10).
FREEZE_REASONS = frozenset({"FRAUD", "BY_CUSTOMER", "OTHER", "NONE"})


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
        source_account_id=_rel_id(data.get("relationships"), "account"),
        destination_account_id=_rel_id(data.get("relationships"), "destinationAccount"),
        created_at=_opt_str(attrs, "createdAt"),
        counterparty_id=(
            _rel_id(data.get("relationships"), "counterParty")
            or _rel_id(data.get("relationships"), "counterparty")
            if kind == "NIP"
            else None
        ),
        session_id=_opt_str(attrs, "sessionId"),
    )


def _unreadable() -> AnchorUnavailable:
    return AnchorUnavailable(200, "unreadable_response")


def _first_str(source: Any, keys: tuple[str, ...]) -> str | None:
    if isinstance(source, dict):
        for key in keys:
            val = source.get(key)
            if isinstance(val, str) and val:
                return val
    return None


def _opt_str(source: Any, key: str) -> str | None:
    val = source.get(key) if isinstance(source, dict) else None
    return val if isinstance(val, str) and val else None


def _parse_inbound_item(item: Any) -> InboundTransfer:
    """One inbound transfer resource. A missing amount, status or account
    proves nothing about the money, so it is unreadable, never a guess."""
    attrs = item.get("attributes") if isinstance(item, dict) else None
    if not isinstance(item, dict) or not isinstance(attrs, dict) or not item.get("id"):
        raise _unreadable()
    rels = item.get("relationships")
    account = rels.get("account") if isinstance(rels, dict) else None
    account_data = account.get("data") if isinstance(account, dict) else None
    account_id = account_data.get("id") if isinstance(account_data, dict) else None
    amount = attrs.get("amount")
    status = attrs.get("status")
    if (
        not isinstance(account_id, str)
        or not account_id
        or not isinstance(status, str)
        or not status
        or not isinstance(amount, int)
        or isinstance(amount, bool)
    ):
        raise _unreadable()
    return InboundTransfer(
        id=str(item["id"]),
        type=str(item.get("type") or ""),
        status=status,
        amount_kobo=amount,
        account_id=account_id,
        reference=_opt_str(attrs, "reference"),
        session_id=_opt_str(attrs, "sessionId"),
        source_account_name=_opt_str(attrs, "sourceAccountName"),
        source_account_number=_opt_str(attrs, "sourceAccountNumber"),
        source_bank_name=_opt_str(attrs.get("sourceBank"), "name"),
        description=_opt_str(attrs, "description"),
        created_at=_opt_str(attrs, "createdAt"),
    )


def _rel_id(rels: Any, name: str) -> str | None:
    rel = rels.get(name) if isinstance(rels, dict) else None
    data = rel.get("data") if isinstance(rel, dict) else None
    return _opt_str(data, "id")


def _int_or_none(val: Any) -> int | None:
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def _parse_transaction(item: Any) -> AnchorTransaction:
    attrs = item.get("attributes") if isinstance(item, dict) else None
    if not isinstance(item, dict) or not isinstance(attrs, dict) or not item.get("id"):
        raise _unreadable()
    rels = item.get("relationships")
    return AnchorTransaction(
        id=str(item["id"]),
        type=str(item.get("type") or ""),
        transaction_type=_opt_str(attrs, "transactionType"),
        direction=_opt_str(attrs, "direction"),
        amount_kobo=_int_or_none(attrs.get("amount")),
        account_id=_rel_id(rels, "account"),
        payment_id=_rel_id(rels, "payment"),
        reference=_opt_str(attrs, "reference"),
        transfer_id=_rel_id(rels, "transfer") or _rel_id(rels, "nipTransfer"),
        session_id=_opt_str(attrs, "sessionId"),
        created_at=_opt_str(attrs, "createdAt"),
    )


def _parse_settlement(item: Any) -> PaymentSettlement:
    attrs = item.get("attributes") if isinstance(item, dict) else None
    if not isinstance(item, dict) or not isinstance(attrs, dict) or not item.get("id"):
        raise _unreadable()
    amount = _int_or_none(attrs.get("amount"))
    settled = _int_or_none(attrs.get("settledAmount"))
    status = _opt_str(attrs, "status")
    if amount is None or settled is None or status is None:
        raise _unreadable()
    return PaymentSettlement(
        id=str(item["id"]), amount_kobo=amount, settled_amount_kobo=settled, status=status
    )


def _parse_payment(item: Any, included: Any = None) -> AnchorPayment:
    """One payment resource. A missing amount, fee or settlement account proves
    nothing about the money, so it is unreadable, never a guess."""
    attrs = item.get("attributes") if isinstance(item, dict) else None
    if not isinstance(item, dict) or not isinstance(attrs, dict) or not item.get("id"):
        raise _unreadable()
    rels = item.get("relationships")
    account_id = _rel_id(rels, "settlementAccount")
    amount = _int_or_none(attrs.get("amount"))
    fee = _int_or_none(attrs.get("fee"))
    if account_id is None or amount is None or fee is None:
        raise _unreadable()
    listed = rels.get("settlements") if isinstance(rels, dict) else None
    refs = listed.get("data") if isinstance(listed, dict) else None
    ids = (
        [str(r["id"]) for r in refs if isinstance(r, dict) and r.get("id")]
        if isinstance(refs, list)
        else []
    )
    settlements = [
        _parse_settlement(i)
        for i in (included if isinstance(included, list) else [])
        if isinstance(i, dict) and i.get("type") == "PaymentSettlement" and i.get("id") in ids
    ]
    party = attrs.get("counterParty")
    return AnchorPayment(
        id=str(item["id"]),
        type=_opt_str(attrs, "type"),
        amount_kobo=amount,
        fee_kobo=fee,
        account_id=account_id,
        reference=_opt_str(attrs, "paymentReference"),
        narration=_opt_str(attrs, "narration"),
        paid_at=_opt_str(attrs, "paidAt"),
        created_at=_opt_str(attrs, "createdAt"),
        currency=_opt_str(attrs, "currency"),
        session_id=_opt_str(attrs, "sessionId"),
        counter_party_name=_opt_str(party, "accountName"),
        counter_party_account=_opt_str(party, "accountNumber"),
        counter_party_bank=_opt_str(party.get("bank") if isinstance(party, dict) else None, "name"),
        settlement_ids=ids,
        settlements=settlements,
    )


def _is_not_found(exc: AnchorError) -> bool:
    detail = exc.detail.lower()
    return (
        exc.status in (404, 412)
        and not isinstance(exc, AnchorUnavailable)
        and "not found" in detail
        # "Endpoint not found" means a wrong URL, not a missing record: retry.
        and "endpoint" not in detail
    )


def _parse_customer(body: Any) -> Customer:
    """Read id + verification only. identificationLevel2 (full BVN) is never touched."""
    data = body.get("data") if isinstance(body, dict) else None
    attrs = data.get("attributes") if isinstance(data, dict) else None
    if not isinstance(data, dict) or not isinstance(attrs, dict) or not data.get("id"):
        raise _unreadable()
    verification = attrs.get("verification")
    if not isinstance(verification, dict):
        raise _unreadable()
    status = verification.get("status")
    if not isinstance(status, str) or not status:
        raise _unreadable()
    level = verification.get("level")
    keys = ("reason", "message", "detail")
    detail = _first_str(verification, keys)
    if detail is None:
        items = verification.get("details")
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and item.get("status") not in (None, "approved"):
                detail = _first_str(item, keys)
                if detail:
                    break
    if detail:
        detail = redact_digits(detail)
    return Customer(
        id=str(data["id"]),
        verification_status=status,
        verification_level=level if isinstance(level, str) else None,
        detail=detail,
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

    async def create_nip_transfer(
        self,
        *,
        source_account_id: str,
        counterparty_id: str,
        amount_kobo: int,
        reference: str,
        reason: str,
    ) -> TransferResult:
        """POST /transfers (NIPTransfer). 201 for PENDING and for FAILED alike:
        the outcome is attributes.status, never the HTTP code. Never retried."""
        if len(reason) > _REASON_MAX_CHARS:
            raise ValueError("reason must be 100 characters or fewer")
        payload = {
            "data": {
                "type": "NIPTransfer",
                "attributes": {
                    "currency": "NGN",
                    "amount": amount_kobo,
                    "reason": reason,
                    "reference": reference,
                },
                "relationships": {
                    "account": {"data": {"type": "DepositAccount", "id": source_account_id}},
                    "counterParty": {"data": {"type": "CounterParty", "id": counterparty_id}},
                },
            }
        }
        return _parse_transfer(await self._request("POST", "/api/v1/transfers", json=payload))

    async def verify_transfer(self, transfer_id: str) -> TransferResult | None:
        """GET /transfers/verify/{id}: queries the provider; same body as GET by
        id and by reference. An unknown id gives None."""
        try:
            body = await self._request(
                "GET", f"/api/v1/transfers/verify/{quote(transfer_id, safe='')}"
            )
        except AnchorError as exc:
            if _is_not_found(exc):
                return None
            raise
        return _parse_transfer(body)

    # ── banks, name enquiry, counterparties ──────────────────────────────
    async def list_banks(self) -> list[Bank]:
        body = await self._request("GET", "/api/v1/banks")
        items = body.get("data")
        if not isinstance(items, list):
            raise AnchorUnavailable(200, "unreadable_response")
        out: list[Bank] = []
        for item in items:
            attrs = item.get("attributes") if isinstance(item, dict) else None
            code = _opt_str(attrs, "nipCode")
            name = _opt_str(attrs, "name")
            if code and name:
                out.append(Bank(code=code, name=name))
        if not out:
            raise AnchorUnavailable(200, "unreadable_response")
        return out

    async def verify_account(self, bank_code: str, account_number: str) -> AccountDetail | None:
        """Name enquiry. None when Anchor says the account/bank does not exist;
        the sandbox never does (it returns a random name for any input)."""
        try:
            body = await self._request(
                "GET",
                f"/api/v1/payments/verify-account/{quote(bank_code, safe='')}"
                f"/{quote(account_number, safe='')}",
            )
        except AnchorError as exc:
            if not isinstance(exc, AnchorUnavailable) and exc.status in _ENQUIRY_MISS_STATUSES:
                return None
            raise
        data = body.get("data")
        attrs = data.get("attributes") if isinstance(data, dict) else None
        bank = attrs.get("bank") if isinstance(attrs, dict) else None
        name = _opt_str(attrs, "accountName")
        bank_name = _opt_str(bank, "name")
        if not name or not bank_name:
            raise AnchorUnavailable(200, "unreadable_response")
        return AccountDetail(
            bank_code=_opt_str(bank, "nipCode") or _opt_str(bank, "id") or bank_code,
            bank_name=bank_name,
            account_name=name,
            account_number=_opt_str(attrs, "accountNumber") or account_number,
        )

    async def create_counterparty(
        self, bank_code: str, account_number: str, account_name: str
    ) -> Counterparty:
        """Idempotent at Anchor: a re-create returns the same id and keeps the
        first name. verifyName is false: we already did the enquiry."""
        payload = {
            "data": {
                "type": "CounterParty",
                "attributes": {
                    "bankCode": bank_code,
                    "accountName": account_name,
                    "accountNumber": account_number,
                    "verifyName": False,
                },
            }
        }
        body = await self._request("POST", "/api/v1/counterparties", json=payload)
        data = body.get("data")
        attrs = data.get("attributes") if isinstance(data, dict) else None
        if not isinstance(data, dict) or not data.get("id") or not isinstance(attrs, dict):
            raise AnchorUnavailable(200, "unreadable_response")
        bank = attrs.get("bank")
        return Counterparty(
            id=str(data["id"]),
            account_name=_opt_str(attrs, "accountName") or account_name,
            bank_code=_opt_str(bank, "nipCode"),
        )

    async def get_transfer(self, transfer_id: str) -> TransferResult | None:
        """GET /transfers/{id}; an unknown id is 404 "Transfer was not found." -> None."""
        try:
            body = await self._request("GET", f"/api/v1/transfers/{quote(transfer_id, safe='')}")
        except AnchorError as exc:
            if _is_not_found(exc):
                return None
            raise
        return _parse_transfer(body)

    # ── inbound transfers (money in) ─────────────────────────────────────
    async def get_inbound_transfer(self, inbound_id: str) -> InboundTransfer | None:
        """Anchor answers an unknown id with 412 "not found" (404 tolerated)."""
        try:
            body = await self._request(
                "GET", f"/api/v1/inbound-transfers/{quote(inbound_id, safe='')}"
            )
        except AnchorError as exc:
            if (
                exc.status in (404, 412)
                and not isinstance(exc, AnchorUnavailable)
                and "not found" in exc.detail.lower()
            ):
                return None
            raise
        return _parse_inbound_item(body.get("data"))

    async def list_inbound_transfers(
        self, account_id: str, *, size: int = 20
    ) -> list[InboundTransfer]:
        body = await self._request(
            "GET", f"/api/v1/inbound-transfers?accountId={quote(account_id, safe='')}&size={size}"
        )
        items = body.get("data")
        if not isinstance(items, list):
            raise _unreadable()
        return [_parse_inbound_item(i) for i in items]

    # ── transactions and payments (bank transfers into a virtual NUBAN) ──
    async def get_transaction(self, transaction_id: str) -> AnchorTransaction | None:
        """Anchor answers an unknown id with 412 "not found" (404 tolerated)."""
        try:
            body = await self._request(
                "GET", f"/api/v1/transactions/{quote(transaction_id, safe='')}"
            )
        except AnchorError as exc:
            if _is_not_found(exc):
                return None
            raise
        return _parse_transaction(body.get("data"))

    async def get_payment(self, payment_id: str) -> AnchorPayment | None:
        try:
            body = await self._request(
                "GET", f"/api/v1/payments/{quote(payment_id, safe='')}?include=PaymentSettlement"
            )
        except AnchorError as exc:
            if _is_not_found(exc):
                return None
            raise
        return _parse_payment(body.get("data"), body.get("included"))

    async def list_payments(self, account_id: str, *, size: int = 20) -> list[AnchorPayment]:
        # accountId filters; settlementAccountId is silently ignored by Anchor.
        body = await self._request(
            "GET", f"/api/v1/payments?accountId={quote(account_id, safe='')}&size={size}"
        )
        items = body.get("data")
        if not isinstance(items, list):
            raise _unreadable()
        out: list[AnchorPayment] = []
        for i in items:
            try:
                out.append(_parse_payment(i))
            except AnchorError:
                # One malformed item must not hide the rest of the page.
                bad_id = _opt_str(i, "id")
                log.warning("anchor_payment_list_item_unreadable id=%s", bad_id)
        return out

    # ── customers, KYC, deposit accounts ─────────────────────────────────
    async def create_customer(self, c: CustomerInput) -> Customer:
        full_name: dict[str, Any] = {"firstName": c.first_name, "lastName": c.last_name}
        if c.middle_name:
            full_name["middleName"] = c.middle_name
        address: dict[str, Any] = {
            "addressLine_1": c.address_line1,
            "city": c.city,
            "state": c.state,
            "country": "NG",
        }
        if c.postal_code:
            address["postalCode"] = c.postal_code
        payload = {
            "data": {
                "type": "IndividualCustomer",
                "attributes": {
                    "fullName": full_name,
                    "address": address,
                    "email": c.email,
                    "phoneNumber": c.phone_local,
                    "metadata": {"timpbills_user_id": c.user_ref},
                },
            }
        }
        return _parse_customer(await self._request("POST", "/api/v1/customers", json=payload))

    async def get_customer(self, customer_id: str) -> Customer:
        body = await self._request("GET", f"/api/v1/customers/{quote(customer_id, safe='')}")
        return _parse_customer(body)

    async def find_customer(
        self, email: str, user_ref: str, *, max_pages: int = 3, size: int = 100
    ) -> Customer | None:
        """Recover a customer after an unseen create. Anchor ignores email filters, so
        page the list (newest first) and match email AND metadata.timpbills_user_id.
        Only id, email and metadata are read from each row: rows carry full BVNs. The
        returned status is "unknown"; call get_customer for the real one."""
        wanted = email.strip().lower()
        for page in range(max_pages):
            body = await self._request("GET", f"/api/v1/customers?size={size}&page={page}")
            rows = body.get("data")
            if not isinstance(rows, list):
                raise _unreadable()
            for row in rows:
                attrs = row.get("attributes") if isinstance(row, dict) else None
                if not isinstance(attrs, dict) or not row.get("id"):
                    continue
                row_email = attrs.get("email")
                meta = attrs.get("metadata")
                if (
                    isinstance(row_email, str)
                    and row_email.strip().lower() == wanted
                    and isinstance(meta, dict)
                    and meta.get("timpbills_user_id") == user_ref
                ):
                    return Customer(id=str(row["id"]), verification_status="unknown")
            if len(rows) < size:
                break
        return None

    async def update_customer_phone(self, customer_id: str, phone_local: str) -> Customer:
        payload = {
            "data": {
                "type": "IndividualCustomer",
                "attributes": {"phoneNumber": phone_local},
            }
        }
        body = await self._request(
            "PUT", f"/api/v1/customers/update/{quote(customer_id, safe='')}", json=payload
        )
        return _parse_customer(body)

    async def verify_customer_tier2(
        self,
        customer_id: str,
        *,
        bvn: str,
        date_of_birth: date,
        gender: Literal["Male", "Female"],
    ) -> None:
        payload = {
            "data": {
                "type": "Verification",
                "attributes": {
                    "level": "TIER_2",
                    "level2": {
                        "bvn": bvn,
                        "dateOfBirth": date_of_birth.isoformat(),
                        "gender": gender,
                    },
                },
            }
        }
        try:
            await self._request(
                "POST",
                f"/api/v1/customers/{quote(customer_id, safe='')}/verification/individual",
                json=payload,
            )
        except AnchorError as exc:
            if (
                exc.status == 400
                and type(exc) is AnchorError
                and "insufficient balance" in exc.detail.lower()
            ):
                raise AnchorMasterUnfunded(exc.status, exc.detail.replace(bvn, "***")) from None
            # Anchor might echo the submitted BVN in a detail: never let it escape.
            raise type(exc)(exc.status, exc.detail.replace(bvn, "***")) from None

    async def create_deposit_account(self, customer_id: str) -> DepositAccount:
        payload = {
            "data": {
                "type": "DepositAccount",
                "attributes": {"productName": "SAVINGS"},
                "relationships": {
                    "customer": {"data": {"type": "IndividualCustomer", "id": customer_id}}
                },
            }
        }
        body = await self._request("POST", "/api/v1/accounts", json=payload)
        data = body.get("data")
        attrs = data.get("attributes") if isinstance(data, dict) else None
        if not isinstance(data, dict) or not isinstance(attrs, dict) or not data.get("id"):
            raise _unreadable()
        return DepositAccount(
            id=str(data["id"]),
            account_name=str(attrs.get("accountName") or ""),
            status=str(attrs.get("status") or ""),
        )

    async def list_customer_deposit_accounts(self, customer_id: str) -> list[DepositAccount]:
        body = await self._request(
            "GET", f"/api/v1/accounts?customerId={quote(customer_id, safe='')}"
        )
        rows = body.get("data")
        if not isinstance(rows, list):
            raise _unreadable()
        out: list[DepositAccount] = []
        for row in rows:
            attrs = row.get("attributes") if isinstance(row, dict) else None
            if not isinstance(row, dict) or not isinstance(attrs, dict) or not row.get("id"):
                raise _unreadable()
            out.append(
                DepositAccount(
                    id=str(row["id"]),
                    account_name=str(attrs.get("accountName") or ""),
                    status=str(attrs.get("status") or ""),
                )
            )
        return out

    async def get_account_numbers(self, deposit_account_id: str) -> list[AccountNumber]:
        body = await self._request(
            "GET", f"/api/v1/account-numbers?AccountId={quote(deposit_account_id, safe='')}"
        )
        rows = body.get("data")
        if not isinstance(rows, list):
            raise _unreadable()
        out: list[AccountNumber] = []
        for row in rows:
            attrs = row.get("attributes") if isinstance(row, dict) else None
            bank = attrs.get("bank") if isinstance(attrs, dict) else None
            if not isinstance(attrs, dict) or not isinstance(bank, dict):
                raise _unreadable()
            number, bank_name, bank_code = (
                attrs.get("accountNumber"),
                bank.get("name"),
                bank.get("code"),
            )
            if not (number and bank_name and bank_code):
                raise _unreadable()
            out.append(
                AccountNumber(
                    account_number=str(number),
                    account_name=str(attrs.get("name") or ""),
                    bank_name=str(bank_name),
                    bank_code=str(bank_code),
                    status=str(attrs.get("status") or ""),
                )
            )
        return out

    async def freeze_account(
        self, deposit_account_id: str, reason: str, *, freeze_reason: str = "OTHER"
    ) -> bool:
        """Freeze a deposit account: money out AND money in fail at Anchor
        (``ACCOUNT_FROZEN`` / ``ACCOUNT_FROZEN_DESTINATION``). ``reason`` is the
        description we store at Anchor (never customer text). Idempotent: Anchor's
        400 "Account is already frozen" counts as success (sandbox capture
        2026-12-09-aml-5b/03); the reason set first is kept.

        Returns True when THIS call froze the account, False when it was already
        frozen. Anchor decides that atomically, so a caller that records "we froze
        it" only on True can never claim a freeze someone else placed."""
        if freeze_reason not in FREEZE_REASONS:
            raise ValueError(f"freeze_reason must be one of {sorted(FREEZE_REASONS)}")
        payload = {
            "data": {
                "type": "DepositAccount",
                "attributes": {"freezeReason": freeze_reason, "freezeDescription": reason},
            }
        }
        try:
            await self._request(
                "POST", f"/api/v1/accounts/{quote(deposit_account_id, safe='')}/freeze",
                json=payload,
            )
        except AnchorError as exc:
            if exc.status == 400 and "already frozen" in exc.detail.lower():
                return False
            raise
        return True

    async def unfreeze_account(self, deposit_account_id: str) -> None:
        """Lift a freeze. The id goes in the body (``/accounts/{id}/unfreeze`` is a
        404). Idempotent: 400 "Account not frozen" counts as success (capture 06)."""
        payload = {"data": {"id": deposit_account_id, "type": "DepositAccount", "attributes": {}}}
        try:
            await self._request("POST", "/api/v1/accounts/unfreeze", json=payload)
        except AnchorError as exc:
            if exc.status == 400 and "not frozen" in exc.detail.lower():
                return
            raise

    async def get_account_freeze(self, deposit_account_id: str) -> tuple[bool, str | None]:
        """Anchor's ``frozen`` flag and ``freezeDescription`` for one deposit
        account (``GET /accounts/{id}``; capture 04 echoes the description)."""
        body = await self._request(
            "GET", f"/api/v1/accounts/{quote(deposit_account_id, safe='')}"
        )
        data = body.get("data")
        attrs = data.get("attributes") if isinstance(data, dict) else None
        frozen = attrs.get("frozen") if isinstance(attrs, dict) else None
        if not isinstance(frozen, bool):
            raise _unreadable()
        desc = attrs.get("freezeDescription")
        return frozen, (desc if isinstance(desc, str) and frozen else None)

    async def get_account_frozen(self, deposit_account_id: str) -> bool:
        return (await self.get_account_freeze(deposit_account_id))[0]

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
        low = detail.lower()
        if status == 400:
            # Customer messages say "already exist" (no s): match them first.
            if "bvn already exist" in low:
                raise AnchorBvnInUse(status, detail)
            if "email already exist" in low:
                raise AnchorEmailInUse(status, detail)
            if "kyc information already submitted" in low:
                raise AnchorKycAlreadySubmitted(status, detail)
            if "does not meet the kyc requirements" in low:
                raise AnchorKycRequired(status, detail)
            if "already exists" in low:
                raise AnchorDuplicateReference(status, detail)
        if status == 412 and "has not completed the required kyc" in low:
            raise AnchorKycRequired(status, detail)
        raise AnchorError(status, detail)
