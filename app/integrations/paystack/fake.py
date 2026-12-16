"""In-memory fake Paystack for tests — deterministic reference handling."""
from dataclasses import dataclass, field
from decimal import Decimal

from app.integrations.paystack.errors import PaystackError
from app.integrations.paystack.schemas import (
    AssignDedicatedAccountResponse,
    BankListItem,
    CreateCustomerResponse,
    DedicatedAccountDetails,
    DvaProvider,
    InitResponse,
    PaystackAuthorization,
    VerifyResponse,
)


@dataclass
class FakePaystackClient:
    # Map our reference → "success" | "failed" | "abandoned"
    _outcomes: dict[str, str] = field(default_factory=dict)
    initialized: list[tuple[str, int]] = field(default_factory=list)
    customers: list[str] = field(default_factory=list)
    deactivated: list[str] = field(default_factory=list)
    _deactivate_rejects: set = field(default_factory=set)
    assigned: list[tuple[str, str, str, str]] = field(default_factory=list)
    _assign_raises: bool = False
    _assign_rejects: str | None = None
    # customer_code -> DedicatedAccountDetails, for the recovery-reconcile path.
    _customer_dva: dict = field(default_factory=dict)

    # Test hooks
    def will_succeed(self, reference: str) -> None:
        self._outcomes[reference] = "success"

    def will_fail(self, reference: str) -> None:
        self._outcomes[reference] = "failed"

    def will_raise_on_assign(self) -> None:
        """Next call to assign_dedicated_account raises (simulates a network
        error before Paystack receives the request). Clears itself after
        firing once, so a subsequent call in the same test succeeds."""
        self._assign_raises = True

    def will_reject_assign(self, message: str) -> None:
        """Next call to assign_dedicated_account is rejected BY Paystack with
        a PaystackError, as opposed to failing in transit like
        will_raise_on_assign. Mirrors a real 400 such as "fidelity-bank is
        not available in test mode". Clears itself after firing once."""
        self._assign_rejects = message

    def will_reject_deactivate(self, dedicated_account_id: str) -> None:
        """Deactivating this dedicated account id is rejected BY Paystack."""
        self._deactivate_rejects.add(dedicated_account_id)

    # Protocol
    async def initialize(
        self, *, amount_kobo: int, email: str, reference: str,
        callback_url: str | None = None, metadata: dict | None = None,
    ) -> InitResponse:
        self.initialized.append((reference, amount_kobo))
        return InitResponse(
            authorization_url=f"https://checkout.paystack.com/fake/{reference}",
            access_code=f"access_{reference}",
            reference=reference,
        )

    async def verify(self, *, reference: str) -> VerifyResponse:
        outcome = self._outcomes.get(reference, "abandoned")
        # Unknown amount in fake — retrieve from initialized
        amount_kobo = next(
            (k for r, k in self.initialized if r == reference), 0
        )
        return VerifyResponse(
            reference=reference,
            status=outcome,
            amount=Decimal(amount_kobo) / Decimal(100),
            paid_at="2026-04-17T12:00:00Z",
            authorization=PaystackAuthorization(
                channel="card",
                last4="4081",
                bank=None,
            ),
        )

    def verify_signature(self, *, raw_body: bytes, signature: str) -> bool:
        # Fake always accepts the literal "FAKE_SIG" signature in tests.
        return signature == "FAKE_SIG"

    # ── Dedicated Virtual Accounts ───────────────────────────────────────
    async def create_customer(
        self, *, email: str, first_name: str, last_name: str, phone: str
    ) -> CreateCustomerResponse:
        # Deterministic by email so a repeat provision maps to one customer
        # (mirrors Paystack's idempotent POST /customer by email).
        self.customers.append(email)
        digest = f"{abs(hash(email)) % 10**10:010d}"
        return CreateCustomerResponse(
            customer_code=f"CUS_fake_{digest}", customer_id=digest
        )

    async def assign_dedicated_account(
        self, *, email: str, first_name: str, middle_name: str, last_name: str,
        phone: str, preferred_bank: str, country: str, account_number: str,
        bvn: str, bank_code: str,
    ) -> AssignDedicatedAccountResponse:
        if self._assign_raises:
            self._assign_raises = False
            raise ConnectionError("simulated network failure before Paystack received the request")
        if self._assign_rejects is not None:
            message, self._assign_rejects = self._assign_rejects, None
            raise PaystackError(message)
        self.assigned.append((email, account_number, bvn, bank_code))
        return AssignDedicatedAccountResponse(
            status=True, message="Assign dedicated account in progress"
        )

    async def fetch_dedicated_account(
        self, *, account_id: str
    ) -> DedicatedAccountDetails:
        return DedicatedAccountDetails(
            account_number="9988776655", account_name="ADA OBI",
            bank_name="Test Bank", bank_slug="test-bank",
            dedicated_account_id=account_id, status="active",
        )

    async def requery_dedicated_account(
        self, *, account_number: str, provider_slug: str
    ) -> AssignDedicatedAccountResponse:
        return AssignDedicatedAccountResponse(status=True, message="requery queued")

    async def deactivate_dedicated_account(self, *, dedicated_account_id: str) -> None:
        if dedicated_account_id in self._deactivate_rejects:
            raise PaystackError("Dedicated account could not be deactivated")
        self.deactivated.append(dedicated_account_id)

    def will_have_dedicated_account(
        self, *, customer_code: str, account_number: str = "9988776655",
        account_name: str = "ADA OBI", bank_name: str = "Test Bank",
        bank_slug: str = "test-bank", dedicated_account_id: str = "dva_recovered",
    ) -> None:
        """Test hook: make fetch_customer_dedicated_account(customer_code)
        return an assigned account (simulates a DVA that Paystack assigned
        but whose webhook we missed)."""
        self._customer_dva[customer_code] = DedicatedAccountDetails(
            account_number=account_number, account_name=account_name,
            bank_name=bank_name, bank_slug=bank_slug,
            dedicated_account_id=dedicated_account_id, status="active",
        )

    async def fetch_customer_dedicated_account(
        self, *, customer_code: str
    ) -> DedicatedAccountDetails | None:
        return self._customer_dva.get(customer_code)

    async def list_dva_providers(self) -> list[DvaProvider]:
        return [DvaProvider(provider_slug="test-bank", bank_name="Test Bank")]

    async def list_banks(self, *, country: str = "nigeria") -> list[BankListItem]:
        return [
            BankListItem(name="Wema Bank", slug="wema-bank", code="035"),
            BankListItem(name="Test Bank", slug="test-bank", code="000"),
            BankListItem(name="Kuda MFB", slug="kuda-bank", code="50211"),
        ]


# NOTE: real Paystack DVA lifecycle events (customeridentification.*,
# dedicatedaccount.assign.*) carry NO top-level ``data.id`` — only nested
# ``data.customer.*`` / ``data.dedicated_account.id``. An earlier version of
# these fakes fabricated a ``data.id``, which masked a production bug where the
# webhook endpoint rejected id-less DVA events with 400. Keep these faithful:
# do NOT reintroduce a top-level ``data.id`` here. The ``event_id`` arg maps to
# the (real) ``dedicated_account.id`` for assign events.
def customer_identification_event(
    *, customer_code: str, success: bool = True, reason: str | None = None,
    event_id: str = "evt_ci",  # noqa: ARG001 — kept for call-site compat; no data.id in real events
) -> dict:
    event = "customeridentification.success" if success else "customeridentification.failed"
    data = {"customer_code": customer_code, "email": "ada@x.co"}
    if not success:
        data["reason"] = reason or "Account resolution failed"
    return {"event": event, "data": data}


def dedicated_account_assign_event(
    *, customer_code: str, success: bool = True, account_number: str | None = None,
    account_name: str | None = None, bank_name: str | None = None,
    bank_slug: str | None = None, reason: str | None = None, event_id: str = "dva_1",
) -> dict:
    event = "dedicatedaccount.assign.success" if success else "dedicatedaccount.assign.failed"
    data: dict = {"customer": {"customer_code": customer_code}}
    if success:
        data["dedicated_account"] = {
            "id": event_id,
            "account_number": account_number,
            "account_name": account_name,
            "bank": {"name": bank_name, "slug": bank_slug},
        }
    else:
        data["reason"] = reason or "Could not assign account"
    return {"event": event, "data": data}


def dva_charge_event(
    *, account_number: str, amount_kobo: int, sender_name: str = "JOHN DOE",
    sender_bank: str = "Kuda MFB", sender_account: str = "1234567890",
    fees: int = 1500, reference: str = "dva-ref", event_id: str = "evt_dva",
) -> dict:
    return {
        "event": "charge.success",
        "data": {
            "id": event_id,
            "reference": reference,
            "amount": amount_kobo,
            "channel": "dedicated_nuban",
            "fees": fees,
            "authorization": {
                "channel": "dedicated_nuban",
                "receiver_bank_account_number": account_number,
                "sender_name": sender_name,
                "sender_bank": sender_bank,
                "sender_bank_account_number": sender_account,
            },
        },
    }
