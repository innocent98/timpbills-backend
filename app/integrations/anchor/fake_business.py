"""Fake of Anchor's business customer API (business plan 4.5, Task B2).

Used in tests and, with ``business_anchor_mode = fake`` (the default
everywhere), on staging for the B10 proof. Every KYB outcome is scripted by a
marker in the business description:

=========================  ===============================================
marker                     what ``start_kyb`` leads to
=========================  ===============================================
(none) or ``[kyb:approved]``  ``approved``
``[kyb:awaiting_documents]``  ``awaiting_documents`` for ``PROOF_OF_ADDRESS``;
                              uploading it again then approves
``[kyb:manual_review]``       ``manual_review`` (``set_kyb_status`` moves it)
``[kyb:rejected]``            ``rejected``
``[kyb:reenter_information]`` ``reenter_information``
``[kyb:error]``               ``error``
=========================  ===============================================

State lives in a small store: in memory for dev and tests, Redis elsewhere,
because staging runs several web and worker processes and they must all see
the same fake business. The fake keeps no identity numbers: officers are kept
as role, names and share only.

The document lists per registration type are **fake** (Anchor's list for
``Business_Name`` is not documented; question K5).
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import date
from decimal import Decimal
from typing import Any, Protocol

from app.core.config import FAKE_ELIGIBLE_ENVS, settings
from app.integrations.anchor.business_schemas import (
    AnchorOfficer,
    BusinessCustomer,
    BusinessDepositAccount,
    BusinessInput,
    CustomerDocument,
    KybStarted,
    KybStatus,
    OfficerInput,
    RequiredDocument,
    to_anchor_industry,
)
from app.integrations.anchor.client import FREEZE_REASONS
from app.integrations.anchor.errors import (
    AnchorDuplicateReference,
    AnchorError,
    AnchorKycRequired,
    AnchorUnavailable,
)
from app.integrations.anchor.schemas import AccountNumber, Balance, DepositAccount, TransferResult

OUTCOMES: tuple[KybStatus, ...] = (
    "approved",
    "awaiting_documents",
    "manual_review",
    "rejected",
    "reenter_information",
    "error",
)
_MARKER = re.compile(r"\[kyb:([a-z_]+)\]")
AWAITED_DOCUMENT = "PROOF_OF_ADDRESS"

# Fake lists. Private_Incorporated follows Anchor's example; Business_Name is
# our guess (K5) and is labelled so in the FE guide.
_REQUIRED: dict[str, tuple[tuple[str, str], ...]] = {
    "Private_Incorporated": (
        ("CERTIFICATE_OF_INCORPORATION", "Certificate of incorporation"),
        ("FORM_CAC_2", "Statement of share capital and return of allotment"),
        ("FORM_CAC_3", "Notice of registered address"),
        ("FORM_CAC_7", "Particulars of directors"),
        ("MEMORANDUM_OF_ASSOCIATION", "Memorandum and articles of association"),
        ("RC_NUMBER", "RC number"),
        ("TIN", "Tax identification number"),
        ("PROOF_OF_ADDRESS", "Proof of business address"),
    ),
    "Business_Name": (
        ("CERTIFICATE_OF_BUSINESS_NAME", "Certificate of registration of business name"),
        ("FORM_CAC_BN_1", "Application for registration of business name"),
        ("BN_NUMBER", "Business name registration number"),
        ("TIN", "Tax identification number"),
        ("PROOF_OF_ADDRESS", "Proof of business address"),
    ),
}
TEXT_DOCUMENTS = frozenset({"RC_NUMBER", "BN_NUMBER", "TIN"})
_TTL_SECONDS = 30 * 24 * 3600


def scripted_outcome(description: str) -> KybStatus:
    m = _MARKER.search(description or "")
    if m and m.group(1) in OUTCOMES:
        return m.group(1)  # type: ignore[return-value]
    return "approved"


# ── state store ────────────────────────────────────────────────────────────


class FakeStore(Protocol):
    def get(self, key: str) -> dict[str, Any] | None: ...
    def put(self, key: str, value: dict[str, Any]) -> None: ...


class MemoryStore:
    def __init__(self) -> None:
        self._rows: dict[str, str] = {}

    def get(self, key: str) -> dict[str, Any] | None:
        raw = self._rows.get(key)
        return json.loads(raw) if raw is not None else None

    def put(self, key: str, value: dict[str, Any]) -> None:
        self._rows[key] = json.dumps(value)


class RedisStore:
    _PREFIX = "anchor:fakebiz:"

    def __init__(self, url: str) -> None:
        from redis import Redis

        self._redis = Redis.from_url(url, decode_responses=True)

    def get(self, key: str) -> dict[str, Any] | None:
        raw = self._redis.get(self._PREFIX + key)
        return json.loads(raw) if isinstance(raw, str) else None

    def put(self, key: str, value: dict[str, Any]) -> None:
        self._redis.set(self._PREFIX + key, json.dumps(value), ex=_TTL_SECONDS)


# ── the fake ───────────────────────────────────────────────────────────────


def _new_id(suffix: str) -> str:
    return f"fake-{secrets.token_hex(6)}-{suffix}"


def _not_found(what: str) -> AnchorError:
    return AnchorError(404, f"{what} not found")


class FakeAnchorBusinessClient:
    def __init__(self, store: FakeStore | None = None) -> None:
        self._store: FakeStore = store or MemoryStore()
        self.calls: list[tuple[str, str]] = []  # (method, id), for tests
        # Test hooks for the next book transfer (merchant QR, Task B8).
        self._transfer_fail: int | None = None
        self._transfer_fail_after_record = False
        self._transfer_pending = False

    def __repr__(self) -> str:
        return f"FakeAnchorBusinessClient(store={type(self._store).__name__})"

    # ── helpers ──
    def _customer(self, customer_id: str) -> dict[str, Any]:
        row = self._store.get(f"cst:{customer_id}")
        if row is None:
            raise _not_found("Customer")
        return row

    def _save(self, customer_id: str, row: dict[str, Any]) -> None:
        self._store.put(f"cst:{customer_id}", row)

    @staticmethod
    def _officer_row(o: OfficerInput, officer_id: str) -> dict[str, Any]:
        return {
            "id": officer_id,
            "role": o.role,
            "first_name": o.first_name,
            "last_name": o.last_name,
            "percent_owned": (
                str(o.percentage_owned)
                if o.role == "OWNER" and o.percentage_owned is not None
                else None
            ),
        }

    @staticmethod
    def _answer(customer_id: str, row: dict[str, Any]) -> BusinessCustomer:
        return BusinessCustomer(
            id=customer_id,
            kyb_status=row["status"],
            raw_status=row["status"],
            customer_status="ACTIVE",
            industry=row["industry"],
            officers=[
                AnchorOfficer(
                    id=o["id"],
                    role=o["role"],
                    first_name=o["first_name"],
                    last_name=o["last_name"],
                    percent_owned=Decimal(o["percent_owned"]) if o["percent_owned"] else None,
                    verification_status="unverified",
                )
                for o in row["officers"].values()
            ],
            required_documents=[RequiredDocument(**d) for d in row["awaiting"]],
            detail=row.get("detail"),
        )

    # ── test and staging hooks ──
    def set_kyb_status(
        self, customer_id: str, status: KybStatus, detail: str | None = None
    ) -> None:
        row = self._customer(customer_id)
        row["status"] = status
        row["detail"] = detail
        self._save(customer_id, row)

    # ── customers ──
    async def create_business_customer(self, business: BusinessInput) -> BusinessCustomer:
        to_anchor_industry(business.industry)  # an unknown industry is refused, as Anchor would
        customer_id = _new_id("anc_bus_cst")
        officers = {}
        for o in business.officers:
            officer_id = _new_id("anc_bus_off")
            officers[officer_id] = self._officer_row(o, officer_id)
        documents = {}
        for doc_type, description in _REQUIRED.get(business.registration_type, ()):
            doc_id = _new_id("anc_doc")
            documents[doc_id] = {
                "type": doc_type,
                "description": description,
                "format": "TEXT" if doc_type in TEXT_DOCUMENTS else "FILE",
                "submitted": False,
                "verified": False,
            }
        row: dict[str, Any] = {
            "status": "unverified",
            "outcome": scripted_outcome(business.description),
            "industry": business.industry,
            "registration_type": business.registration_type,
            "officers": officers,
            "documents": documents,
            "awaiting": [],
            "accounts": [],
            "detail": None,
        }
        self._save(customer_id, row)
        self.calls.append(("create_business_customer", customer_id))
        return self._answer(customer_id, row)

    async def get_business_customer(self, customer_id: str) -> BusinessCustomer:
        self.calls.append(("get_business_customer", customer_id))
        return self._answer(customer_id, self._customer(customer_id))

    # ── officers ──
    async def add_officer(self, customer_id: str, officer: OfficerInput) -> AnchorOfficer:
        row = self._customer(customer_id)
        officer_id = _new_id("anc_bus_off")
        row["officers"][officer_id] = self._officer_row(officer, officer_id)
        self._save(customer_id, row)
        self.calls.append(("add_officer", officer_id))
        return AnchorOfficer(
            id=officer_id,
            role=officer.role,
            first_name=officer.first_name,
            last_name=officer.last_name,
            percent_owned=officer.percentage_owned if officer.role == "OWNER" else None,
            verification_status="unverified",
        )

    async def update_officer(
        self, customer_id: str, officer_id: str, officer: OfficerInput
    ) -> None:
        row = self._customer(customer_id)
        if officer_id not in row["officers"]:
            raise _not_found("Officer")
        row["officers"][officer_id] = self._officer_row(officer, officer_id)
        self._save(customer_id, row)
        self.calls.append(("update_officer", officer_id))

    async def remove_officer(self, customer_id: str, officer_id: str) -> None:
        row = self._customer(customer_id)
        if row["officers"].pop(officer_id, None) is None:
            raise _not_found("Officer")
        self._save(customer_id, row)
        self.calls.append(("remove_officer", officer_id))

    # ── documents ──
    async def list_required_documents(
        self, registration_type: str, registration_date: date
    ) -> list[RequiredDocument]:
        return [
            RequiredDocument(type=t, description=d) for t, d in _REQUIRED.get(registration_type, ())
        ]

    async def list_customer_documents(self, customer_id: str) -> list[CustomerDocument]:
        row = self._customer(customer_id)
        return [
            CustomerDocument(
                id=doc_id,
                document_type=d["type"],
                format=d["format"],
                submitted=d["submitted"],
                verified=d["verified"],
            )
            for doc_id, d in row["documents"].items()
        ]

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
        if file is None and text is None:
            raise ValueError("a document needs a file or a text value")
        row = self._customer(customer_id)
        doc = row["documents"].get(document_id)
        if doc is None:
            raise _not_found("Document")
        doc["submitted"] = True
        awaited = {d["type"] for d in row["awaiting"]}
        if row["status"] == "awaiting_documents" and doc["type"] in awaited:
            row["awaiting"] = [d for d in row["awaiting"] if d["type"] != doc["type"]]
            if not row["awaiting"]:
                row["status"] = "approved"
        self._save(customer_id, row)
        self.calls.append(("upload_document", document_id))

    # ── KYB ──
    async def start_kyb(self, customer_id: str) -> KybStarted:
        row = self._customer(customer_id)
        outcome = row["outcome"]
        row["status"] = outcome
        row["awaiting"] = []
        row["detail"] = None
        if outcome == "awaiting_documents":
            for doc_id, d in row["documents"].items():
                if d["type"] == AWAITED_DOCUMENT:
                    d["submitted"] = False
            row["awaiting"] = [
                {"type": AWAITED_DOCUMENT, "description": "Proof of business address"}
            ]
        elif outcome in ("rejected", "reenter_information", "error", "manual_review"):
            row["detail"] = f"fake {outcome}"
        self._save(customer_id, row)
        self.calls.append(("start_kyb", customer_id))
        return KybStarted(message="Business verification started")

    # ── accounts ──
    async def create_current_account(self, customer_id: str) -> BusinessDepositAccount:
        row = self._customer(customer_id)
        if row["status"] != "approved":
            raise AnchorKycRequired(412, "Customer has not completed the required KYC")
        account_id = _new_id("anc_acc")
        last4 = f"{secrets.randbelow(10_000):04d}"
        row["accounts"].append(account_id)
        self._save(customer_id, row)
        self._store.put(
            f"acc:{account_id}",
            {"frozen": False, "reason": None, "last4": last4, "balance_kobo": 0},
        )
        self.calls.append(("create_current_account", account_id))
        return BusinessDepositAccount(
            id=account_id,
            account_name="FAKE BUSINESS ACCOUNT",
            status="ACTIVE",
            account_type="CURRENT",
            account_number_masked=f"******{last4}",
        )

    async def list_customer_deposit_accounts(self, customer_id: str) -> list[DepositAccount]:
        row = self._customer(customer_id)
        return [
            DepositAccount(id=a, account_name="FAKE BUSINESS ACCOUNT", status="ACTIVE")
            for a in row["accounts"]
        ]

    def _account(self, account_id: str) -> dict[str, Any]:
        acc = self._store.get(f"acc:{account_id}")
        if acc is None:
            raise _not_found("Account")
        return acc

    async def get_account_numbers(self, deposit_account_id: str) -> list[AccountNumber]:
        acc = self._account(deposit_account_id)
        return [
            AccountNumber(
                account_number=f"000000{acc['last4']}",
                account_name="FAKE BUSINESS ACCOUNT",
                bank_name="FAKE BANK",
                bank_code="000000",
                status="ACTIVE",
            )
        ]

    async def get_balance(self, account_id: str) -> Balance:
        kobo = int(self._account(account_id).get("balance_kobo", 0))
        return Balance(available_kobo=kobo, ledger_kobo=kobo, hold_kobo=0, pending_kobo=0)

    def credit_account(self, account_id: str, amount_kobo: int) -> None:
        """Money arriving at Anchor (a payment into the business account)."""
        acc = self._account(account_id)
        acc["balance_kobo"] = int(acc.get("balance_kobo", 0)) + amount_kobo
        self._store.put(f"acc:{account_id}", acc)

    # ── book transfers into a business account (merchant QR, Task B8) ──
    # The fake holds only business accounts: the payer's side lives in the
    # money client's own fake, so the source is not checked or debited here.

    def fail_next_transfer(self, status: int, *, after_record: bool = False) -> None:
        """The next create raises ``status``. With ``after_record`` the
        transfer is recorded and completed first (the answer was lost)."""
        self._transfer_fail = status
        self._transfer_fail_after_record = after_record

    def hold_next_transfer(self) -> None:
        """The next create answers PENDING; ``settle_transfer`` finishes it."""
        self._transfer_pending = True

    def settle_transfer(self, reference: str, status: str = "COMPLETED") -> None:
        row = self._store.get(f"trf:{reference}")
        if row is None:
            raise _not_found("Transfer")
        if row["status"] == "PENDING" and status == "COMPLETED":
            self.credit_account(row["destination_account_id"], int(row["amount_kobo"]))
        row["status"] = status
        if status == "FAILED":
            row["failure_reason"] = "FAILED"
        self._store.put(f"trf:{reference}", row)

    @staticmethod
    def _raise_for(status: int) -> None:
        if status in (502, 503, 504):
            raise AnchorUnavailable(status, f"HTTP {status}")
        raise AnchorError(status, f"HTTP {status}")

    async def create_book_transfer(
        self,
        *,
        source_account_id: str,
        destination_account_id: str,
        amount_kobo: int,
        reference: str,
        reason: str,
    ) -> TransferResult:
        fail, after = self._transfer_fail, self._transfer_fail_after_record
        self._transfer_fail, self._transfer_fail_after_record = None, False
        if fail is not None and not after:
            self._raise_for(fail)
        if self._store.get(f"trf:{reference}") is not None:
            raise AnchorDuplicateReference(400, f"Transfer with reference {reference} exists")
        if reference != reference.lower() or len(reason.encode("utf-8")) > 100:
            raise AnchorError(400, "Invalid input supplied")
        acc = self._account(destination_account_id)
        pending, self._transfer_pending = self._transfer_pending, False
        status = "FAILED" if acc["frozen"] else "PENDING" if pending else "COMPLETED"
        row = {
            "id": _new_id("anc_trsf"),
            "reference": reference,
            "status": status,
            "amount_kobo": amount_kobo,
            "failure_reason": "ACCOUNT_FROZEN_DESTINATION" if acc["frozen"] else None,
            "source_account_id": source_account_id,
            "destination_account_id": destination_account_id,
        }
        self._store.put(f"trf:{reference}", row)
        self._store.put(f"trfid:{row['id']}", {"reference": reference})
        if status == "COMPLETED":
            self.credit_account(destination_account_id, amount_kobo)
        self.calls.append(("create_book_transfer", reference))
        if fail is not None:
            self._raise_for(fail)
        return self._transfer(row)

    @staticmethod
    def _transfer(row: dict[str, Any]) -> TransferResult:
        return TransferResult(
            id=row["id"],
            reference=row["reference"],
            status=row["status"],
            amount_kobo=int(row["amount_kobo"]),
            failure_reason=row["failure_reason"],
            kind="BOOK",
            source_account_id=row["source_account_id"],
            destination_account_id=row["destination_account_id"],
        )

    async def get_transfer_by_reference(self, reference: str) -> TransferResult | None:
        row = self._store.get(f"trf:{reference}")
        return self._transfer(row) if row is not None else None

    async def get_transfer(self, transfer_id: str) -> TransferResult | None:
        ref = self._store.get(f"trfid:{transfer_id}")
        return await self.get_transfer_by_reference(ref["reference"]) if ref else None

    async def freeze_account(
        self, deposit_account_id: str, reason: str, *, freeze_reason: str = "OTHER"
    ) -> bool:
        if freeze_reason not in FREEZE_REASONS:
            raise ValueError(f"freeze_reason must be one of {sorted(FREEZE_REASONS)}")
        acc = self._account(deposit_account_id)
        if acc["frozen"]:
            return False
        acc.update(frozen=True, reason=reason)
        self._store.put(f"acc:{deposit_account_id}", acc)
        self.calls.append(("freeze_account", deposit_account_id))
        return True

    async def unfreeze_account(self, deposit_account_id: str) -> None:
        acc = self._account(deposit_account_id)
        acc.update(frozen=False, reason=None)
        self._store.put(f"acc:{deposit_account_id}", acc)
        self.calls.append(("unfreeze_account", deposit_account_id))

    async def get_account_freeze(self, deposit_account_id: str) -> tuple[bool, str | None]:
        acc = self._account(deposit_account_id)
        return bool(acc["frozen"]), acc["reason"] if acc["frozen"] else None


# ── selection ──────────────────────────────────────────────────────────────

_memory_singleton: FakeAnchorBusinessClient = FakeAnchorBusinessClient()
_redis_singleton: FakeAnchorBusinessClient | None = None


def get_fake_business_anchor() -> FakeAnchorBusinessClient:
    """In memory where only one process matters (dev, tests); Redis elsewhere."""
    global _redis_singleton
    if settings.ENVIRONMENT.strip().lower() in FAKE_ELIGIBLE_ENVS:
        return _memory_singleton
    if _redis_singleton is None:
        _redis_singleton = FakeAnchorBusinessClient(store=RedisStore(settings.REDIS_URL))
    return _redis_singleton


def reset_fake_business_anchor() -> FakeAnchorBusinessClient:
    global _memory_singleton
    _memory_singleton = FakeAnchorBusinessClient()
    return _memory_singleton
