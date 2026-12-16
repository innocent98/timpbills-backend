"""In-memory Anchor fake for dev and tests. Mirrors AnchorClient's surface."""

from datetime import date
from typing import Literal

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
from app.integrations.anchor.fake_cards import FakeCardsMixin
from app.integrations.anchor.fake_cards_state import CardState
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
)

NipOutcome = Literal["PENDING", "COMPLETED", "FAILED", "REVERSED"]

# A small slice of the sandbox list (292 banks), enough for routing tests.
_DEFAULT_BANKS = (
    ("000014", "ACCESS BANK"),
    ("000023", "PROVIDUS BANK"),
    ("000013", "GTBANK PLC"),
    ("000004", "UNITED BANK FOR AFRICA"),
    ("090365", "CORESTEP MICROFINANCE BANK"),
)

KycOutcome = Literal[
    "approved", "rejected_phone", "rejected_other", "rejected_policy", "error", "pending"
]
_OUTCOME_STATUS = {
    "approved": "approved",
    "rejected_phone": "rejected",
    "rejected_other": "rejected",
    "rejected_policy": "rejected",
    "error": "error",
    "pending": "pending",
}
_OUTCOME_DETAIL = {
    "rejected_phone": "Phone number does not match the BVN record",
    "rejected_other": "Identity details do not match the BVN record",
    "rejected_policy": "Customer failed compliance screening",
}


class FakeAnchorClient(FakeCardsMixin):
    def __init__(self, card_state: CardState | None = None) -> None:
        """``card_state`` holds the fake cards: memory by default, Redis for
        the shared staging fake (``factory.select_anchor_card_client``)."""
        self._init_cards(card_state)
        self._balances: dict[str, int] = {}
        self._transfers: dict[str, TransferResult] = {}
        self._transfers_by_id: dict[str, TransferResult] = {}
        self._org_accounts: list[OrgAccount] = []
        self._fail_next: int | None = None
        self._fail_after_record: bool = False
        self._seq = 0
        self._inbound: dict[str, InboundTransfer] = {}
        self._payments: dict[str, AnchorPayment] = {}
        self._transactions: dict[str, AnchorTransaction] = {}
        self._payment_txn: dict[str, str] = {}
        self._customers: dict[str, Customer] = {}
        self._customer_inputs: dict[str, CustomerInput] = {}
        self._submitted: set[str] = set()
        self._accounts: dict[str, DepositAccount] = {}
        self._account_customer: dict[str, str] = {}
        self._number_polls: dict[str, int] = {}
        self._kyc_outcome: KycOutcome = "approved"
        self._number_after_polls = 0
        self._master_unfunded = False
        self.bvn_registry: dict[str, str] = {}  # bvn -> customer id
        self.frozen: dict[str, str] = {}  # deposit account id -> reason
        self.frozen_destination: set[str] = set()  # transfers INTO these FAIL
        self.freeze_reasons: dict[str, str] = {}  # account id -> freezeReason sent
        self.reasons: dict[str, str] = {}  # reference -> reason sent on create
        self.banks: list[Bank] = [Bank(code=c, name=n) for c, n in _DEFAULT_BANKS]
        self._account_names: dict[tuple[str, str], str] = {}
        self._account_misses: set[tuple[str, str]] = set()
        self._counterparties: dict[tuple[str, str], Counterparty] = {}
        self._nip_outcome: NipOutcome = "PENDING"
        self._nip_failure: str | None = None
        self._nip_fail_next: int | None = None
        self._nip_fail_after_record = False

    # ── test hooks ───────────────────────────────────────────────────────
    def fail_next(self, status: int, after_record: bool = False) -> None:
        """Fail the next call. With after_record=True the next create_book_transfer
        is recorded (and balances move) first, then raises: the request reached
        Anchor but the caller saw a timeout/5xx. Other calls ignore the flag."""
        self._fail_next = status
        self._fail_after_record = after_record

    def add_deposit_account(self, account_id: str, name: str = "Test Account") -> str:
        """Register a deposit account directly (no customer or KYC steps)."""
        self._accounts[account_id] = DepositAccount(
            id=account_id, account_name=name, status="ACTIVE"
        )
        return account_id

    def freeze(self, account_id: str) -> None:
        """Debits from this account become FAILED ACCOUNT_FROZEN (no balance moves)."""
        self.frozen[account_id] = "test"

    def unfreeze(self, account_id: str) -> None:
        self.frozen.pop(account_id, None)

    def freeze_destination(self, account_id: str) -> None:
        """Transfers INTO this account become FAILED ACCOUNT_FROZEN_DESTINATION
        (no balance moves), as the sandbox does (Task 0, probe 36)."""
        self.frozen_destination.add(account_id)

    # NIP test hooks -------------------------------------------------------
    def set_account_name(self, bank_code: str, account_number: str, name: str) -> None:
        """Name enquiry answer for this bank and number (default: a fixed name)."""
        self._account_names[(bank_code, account_number)] = name

    def miss_account(self, bank_code: str, account_number: str) -> None:
        """Name enquiry for this bank and number finds no account (None)."""
        self._account_misses.add((bank_code, account_number))

    def set_nip_outcome(
        self, status: NipOutcome, failure_reason: str | None = "SYSTEM_UNAVAILABLE"
    ) -> None:
        """Outcome of NIP creates from now on (default PENDING). FAILED carries
        `failure_reason`; frozen and insufficient balance still fail naturally."""
        self._nip_outcome = status
        self._nip_failure = failure_reason

    def fail_next_nip_create(self, status: int, after_record: bool = False) -> None:
        """Fail the next create_nip_transfer only (lookups are untouched). With
        after_record=True the transfer is recorded and debited first."""
        self._nip_fail_next = status
        self._nip_fail_after_record = after_record

    def settle_nip(
        self, reference_or_id: str, status: NipOutcome, failure_reason: str | None = None
    ) -> TransferResult:
        """Move a NIP transfer to its next state, as Anchor would later. FAILED
        and REVERSED release the amount back to the source account."""
        current = self._transfers.get(reference_or_id) or self._transfers_by_id[reference_or_id]
        was_debited = current.status in ("PENDING", "COMPLETED")
        update: dict = {"status": status, "failure_reason": failure_reason}
        if status == "COMPLETED":
            update["session_id"] = "1232323232323232323"
        done = current.model_copy(update=update)
        if status in ("FAILED", "REVERSED") and was_debited and current.source_account_id:
            self._balances[current.source_account_id] = (
                self._balances.get(current.source_account_id, 0) + current.amount_kobo
            )
        self._transfers[done.reference] = done
        self._transfers_by_id[done.id] = done
        return done

    def set_kyc_outcome(self, outcome: KycOutcome) -> None:
        """Outcome applied to the status of customers verified from now on."""
        self._kyc_outcome = outcome

    def number_after_polls(self, n: int) -> None:
        """get_account_numbers returns [] for the first n calls per account."""
        self._number_after_polls = n

    def set_master_unfunded(self, unfunded: bool) -> None:
        self._master_unfunded = unfunded

    def set_balance(self, account_id: str, kobo: int) -> None:
        self._balances[account_id] = kobo

    def add_org_account(self, account_id: str, account_type: str) -> None:
        self._org_accounts.append(OrgAccount(id=account_id, account_type=account_type))

    @staticmethod
    def _raise_for(status: int) -> None:
        if status in (502, 503, 504):
            raise AnchorUnavailable(status, f"HTTP {status}")
        raise AnchorError(status, f"HTTP {status}")

    def _maybe_fail(self) -> None:
        if self._fail_next is not None and not self._fail_after_record:
            status, self._fail_next = self._fail_next, None
            self._raise_for(status)

    # ── public API ───────────────────────────────────────────────────────
    async def list_org_accounts(self, account_type: str | None = None) -> list[OrgAccount]:
        self._maybe_fail()
        return [a for a in self._org_accounts if account_type in (None, a.account_type)]

    async def get_balance(self, account_id: str) -> Balance:
        self._maybe_fail()
        kobo = self._balances.get(account_id, 0)
        return Balance(available_kobo=kobo, ledger_kobo=kobo, hold_kobo=0, pending_kobo=0)

    async def create_book_transfer(
        self,
        *,
        source_account_id: str,
        destination_account_id: str,
        amount_kobo: int,
        reference: str,
        reason: str,
    ) -> TransferResult:
        deferred_status: int | None = None
        if self._fail_after_record and self._fail_next is not None:
            # Consume the hook now so it is cleared even if we raise a duplicate.
            deferred_status, self._fail_next = self._fail_next, None
            self._fail_after_record = False
        else:
            self._maybe_fail()
        if reference in self._transfers:
            raise AnchorDuplicateReference(
                400, f"Transfer with reference {reference} already exists"
            )
        if reference != reference.lower():
            # The real API answers 400 "Invalid input ... for field reference".
            raise AnchorError(400, "Invalid input supplied for field reference")
        self._seq += 1
        if len(reason.encode("utf-8")) > 100:
            # The real API answers 400 "Invalid input ... supplied for field reason".
            raise AnchorError(400, "Invalid input supplied for field reason")
        self.reasons[reference] = reason
        frozen = source_account_id in self.frozen
        frozen_dest = destination_account_id in self.frozen_destination
        insufficient = self._balances.get(source_account_id, 0) < amount_kobo
        failed = frozen or frozen_dest or insufficient
        result = TransferResult(
            id=f"fake-{self._seq}-anc_trsf",
            reference=reference,
            status="FAILED" if failed else "COMPLETED",
            amount_kobo=amount_kobo,
            failure_reason=(
                "ACCOUNT_FROZEN"
                if frozen
                else "ACCOUNT_FROZEN_DESTINATION"
                if frozen_dest
                else "INSUFFICIENT_BALANCE"
                if insufficient
                else None
            ),
            kind="BOOK",
            source_account_id=source_account_id,
            destination_account_id=destination_account_id,
            created_at="2026-12-03T10:00:00",
        )
        if not failed:
            self._balances[source_account_id] = (
                self._balances.get(source_account_id, 0) - amount_kobo
            )
            self._balances[destination_account_id] = (
                self._balances.get(destination_account_id, 0) + amount_kobo
            )
        self._transfers[reference] = result
        self._transfers_by_id[result.id] = result
        if deferred_status is not None:
            self._raise_for(deferred_status)
        return result

    async def create_nip_transfer(
        self,
        *,
        source_account_id: str,
        counterparty_id: str,
        amount_kobo: int,
        reference: str,
        reason: str,
    ) -> TransferResult:
        if len(reason) > 100:
            raise ValueError("reason must be 100 characters or fewer")
        deferred_status: int | None = None
        if self._nip_fail_next is not None:
            hooked, self._nip_fail_next = self._nip_fail_next, None
            after_record, self._nip_fail_after_record = self._nip_fail_after_record, False
            if after_record:
                deferred_status = hooked
            else:
                self._raise_for(hooked)
        self._maybe_fail()
        if reference in self._transfers:
            raise AnchorDuplicateReference(
                400, f"Transfer with reference {reference} already exists"
            )
        if reference != reference.lower():
            raise AnchorError(400, "Invalid input supplied for field reference")
        self._seq += 1
        self.reasons[reference] = reason
        if source_account_id in self.frozen:
            status, failure = "FAILED", "ACCOUNT_FROZEN"
        elif self._balances.get(source_account_id, 0) < amount_kobo:
            status, failure = "FAILED", "INSUFFICIENT_BALANCE"
        elif self._nip_outcome == "FAILED":
            status, failure = "FAILED", self._nip_failure
        else:
            status, failure = self._nip_outcome, None
        result = TransferResult(
            id=f"fake-{self._seq}-anc_trsf",
            reference=reference,
            status=status,  # type: ignore[arg-type]
            amount_kobo=amount_kobo,
            failure_reason=failure,
            kind="NIP",
            source_account_id=source_account_id,
            counterparty_id=counterparty_id,
            session_id="1232323232323232323" if status == "COMPLETED" else None,
            created_at="2026-12-09T10:00:00",
        )
        if status in ("PENDING", "COMPLETED"):
            # The sandbox debits available and ledger at create (Task 0, probe 41).
            self._balances[source_account_id] = (
                self._balances.get(source_account_id, 0) - amount_kobo
            )
        self._transfers[reference] = result
        self._transfers_by_id[result.id] = result
        if deferred_status is not None:
            self._raise_for(deferred_status)
        return result

    async def verify_transfer(self, transfer_id: str) -> TransferResult | None:
        return await self.get_transfer(transfer_id)

    async def list_banks(self) -> list[Bank]:
        self._maybe_fail()
        return list(self.banks)

    async def verify_account(self, bank_code: str, account_number: str) -> AccountDetail | None:
        self._maybe_fail()
        if (bank_code, account_number) in self._account_misses:
            return None
        bank = next((b for b in self.banks if b.code == bank_code), None)
        return AccountDetail(
            bank_code=bank_code,
            bank_name=bank.name if bank else "NIP VIRTUAL BANK",
            account_name=self._account_names.get((bank_code, account_number), "TEST ACCOUNT NAME"),
            account_number=account_number,
        )

    async def create_counterparty(
        self, bank_code: str, account_number: str, account_name: str
    ) -> Counterparty:
        """Idempotent like Anchor: a re-create returns the same id and the
        first name."""
        self._maybe_fail()
        key = (bank_code, account_number)
        existing = self._counterparties.get(key)
        if existing is not None:
            return existing
        self._seq += 1
        cp = Counterparty(
            id=f"fake-{self._seq}-anc_cp", account_name=account_name, bank_code=bank_code
        )
        self._counterparties[key] = cp
        return cp

    async def get_transfer_by_reference(self, reference: str) -> TransferResult | None:
        try:
            self._maybe_fail()
        except AnchorUnavailable:
            raise
        except AnchorError as exc:
            if exc.status != 404:  # real client maps a lookup 404 to None
                raise
            return None
        return self._transfers.get(reference)

    async def get_transfer(self, transfer_id: str) -> TransferResult | None:
        try:
            self._maybe_fail()
        except AnchorUnavailable:
            raise
        except AnchorError as exc:
            if exc.status not in (404, 412):  # real client maps "not found" to None
                raise
            return None
        return self._transfers_by_id.get(transfer_id)

    # ── inbound transfers (money in) ─────────────────────────────────────
    def add_inbound(
        self,
        account_id: str,
        amount_kobo: int,
        *,
        status: str = "COMPLETED",
        type: str = "InboundNIPTransfer",
        sender_name: str = "James Doe Smith",
        sender_account: str = "8166666666",
        bank: str = "Paycom(opay)",
    ) -> str:
        """Record an inbound transfer; a COMPLETED one raises the account balance."""
        self._seq += 1
        inbound_id = f"fake-inb-{self._seq:06d}-anc_inb_trsf"
        self._inbound[inbound_id] = InboundTransfer(
            id=inbound_id,
            type=type,
            status=status,
            amount_kobo=amount_kobo,
            account_id=account_id,
            reference=f"fake-inb-ref-{self._seq:06d}",
            session_id=f"{self._seq:030d}",
            source_account_name=sender_name,
            source_account_number=sender_account,
            source_bank_name=bank,
            description=f"Transfer from {sender_name}",
            created_at="2026-12-03T10:00:00",
        )
        if status == "COMPLETED":
            self._balances[account_id] = self._balances.get(account_id, 0) + amount_kobo
        return inbound_id

    async def get_inbound_transfer(self, inbound_id: str) -> InboundTransfer | None:
        try:
            self._maybe_fail()
        except AnchorUnavailable:
            raise
        except AnchorError as exc:
            if exc.status not in (404, 412):  # real client maps "not found" to None
                raise
            return None
        return self._inbound.get(inbound_id)

    async def list_inbound_transfers(
        self, account_id: str, *, size: int = 20
    ) -> list[InboundTransfer]:
        self._maybe_fail()
        rows = [t for t in self._inbound.values() if t.account_id == account_id]
        return list(reversed(rows))[:size]

    # ── transactions and payments (bank transfers into a virtual NUBAN) ──
    def add_transaction(
        self,
        account_id: str,
        amount_kobo: int,
        *,
        type: str = "NIPTransaction",
        transaction_type: str = "Settlement",
        direction: str = "Credit",
        payment_id: str | None = None,
    ) -> str:
        self._seq += 1
        txn_id = f"fake-txn-{self._seq:06d}-anc_txn"
        self._transactions[txn_id] = AnchorTransaction(
            id=txn_id,
            type=type,
            transaction_type=transaction_type,
            direction=direction,
            amount_kobo=amount_kobo,
            account_id=account_id,
            payment_id=payment_id,
            created_at="2026-12-03T10:00:00",
        )
        return txn_id

    def add_payment(
        self,
        account_id: str,
        amount_kobo: int,
        *,
        fee_kobo: int = 0,
        settled: bool = True,
        sender_name: str = "James Doe Smith",
        sender_account: str = "8166666666",
        bank: str = "Paycom(opay)",
        paid_at: str = "2026-12-03T10:00:00",
    ) -> str:
        """Record a payment; a settled one also gets its PaymentSettlement and
        NIPTransaction and raises the account balance. Unsettled ones have no
        settlements until ``settle_payment`` (Anchor settles after about 30 s)."""
        self._seq += 1
        payment_id = f"fake-py-{self._seq:06d}-anc_py"
        self._payments[payment_id] = AnchorPayment(
            id=payment_id,
            type="BankTransfer",
            amount_kobo=amount_kobo,
            fee_kobo=fee_kobo,
            account_id=account_id,
            reference=f"fake-py-ref-{self._seq:06d}",
            narration=f"Transfer from {sender_name}",
            paid_at=paid_at,
            created_at=paid_at,
            currency="NGN",
            counter_party_name=sender_name,
            counter_party_account=sender_account,
            counter_party_bank=bank,
        )
        if settled:
            self.settle_payment(payment_id)
        return payment_id

    def settle_payment(self, payment_id: str) -> None:
        """Settle the payment: the net amount lands in its account."""
        p = self._payments[payment_id]
        self._seq += 1
        settled = p.amount_kobo - p.fee_kobo
        settlement = PaymentSettlement(
            id=f"fake-set-{self._seq:06d}-anc_set",
            amount_kobo=p.amount_kobo,
            settled_amount_kobo=settled,
            status="COMPLETED",
        )
        p.settlement_ids = [*p.settlement_ids, settlement.id]
        p.settlements = [*p.settlements, settlement]
        self._payment_txn[payment_id] = self.add_transaction(
            p.account_id, settled, payment_id=payment_id
        )
        self._balances[p.account_id] = self._balances.get(p.account_id, 0) + settled

    def transaction_id_for(self, payment_id: str) -> str:
        return self._payment_txn[payment_id]

    async def get_transaction(self, transaction_id: str) -> AnchorTransaction | None:
        if self._injected_not_found():
            return None
        return self._transactions.get(transaction_id)

    async def get_payment(self, payment_id: str) -> AnchorPayment | None:
        if self._injected_not_found():
            return None
        p = self._payments.get(payment_id)
        return p.model_copy(deep=True) if p is not None else None

    async def list_payments(self, account_id: str, *, size: int = 20) -> list[AnchorPayment]:
        self._maybe_fail()
        rows = [p for p in self._payments.values() if p.account_id == account_id]
        # Like Anchor's list, carry ids only (no included settlements).
        return [p.model_copy(update={"settlements": []}, deep=True) for p in reversed(rows)][:size]

    def _injected_not_found(self) -> bool:
        """True when fail_next injected a 404/412 (the real client maps "not found" to None)."""
        try:
            self._maybe_fail()
        except AnchorUnavailable:
            raise
        except AnchorError as exc:
            if exc.status not in (404, 412):
                raise
            return True
        return False

    # ── customers, KYC, deposit accounts ─────────────────────────────────
    def _customer(self, customer_id: str) -> Customer:
        found = self._customers.get(customer_id)
        if found is None:
            raise AnchorError(404, "Customer not found")
        return found.model_copy()

    async def create_customer(self, c: CustomerInput) -> Customer:
        self._maybe_fail()
        if any(i.email.lower() == c.email.lower() for i in self._customer_inputs.values()):
            raise AnchorEmailInUse(400, "Customer with Email already exist in this Organization.")
        self._seq += 1
        cid = f"fake-{self._seq}-anc_ind_cst"
        cust = Customer(id=cid, verification_status="unverified")
        self._customers[cid] = cust
        self._customer_inputs[cid] = c
        return cust.model_copy()

    async def get_customer(self, customer_id: str) -> Customer:
        self._maybe_fail()
        return self._customer(customer_id)

    async def find_customer(
        self, email: str, user_ref: str, *, max_pages: int = 3, size: int = 100
    ) -> Customer | None:
        self._maybe_fail()
        for cid in reversed(list(self._customer_inputs)):  # newest first
            c = self._customer_inputs[cid]
            if c.email.lower() == email.lower() and c.user_ref == user_ref:
                return Customer(id=cid, verification_status="unknown")
        return None

    async def update_customer_phone(self, customer_id: str, phone_local: str) -> Customer:
        self._maybe_fail()
        cust = self._customer(customer_id)
        if customer_id in self._submitted:
            raise AnchorKycAlreadySubmitted(400, "Kyc information already submitted")
        self._customer_inputs[customer_id].phone_local = phone_local
        return cust

    async def verify_customer_tier2(
        self,
        customer_id: str,
        *,
        bvn: str,
        date_of_birth: date,
        gender: Literal["Male", "Female"],
    ) -> None:
        self._maybe_fail()
        self._customer(customer_id)
        if self._master_unfunded:
            raise AnchorMasterUnfunded(400, "Insufficient balance")
        owner = self.bvn_registry.get(bvn)
        if owner is not None and owner != customer_id:
            raise AnchorBvnInUse(400, "Customer with BVN already exist in this Organization.")
        self.bvn_registry[bvn] = customer_id
        self._submitted.add(customer_id)
        outcome = self._kyc_outcome
        self._customers[customer_id] = Customer(
            id=customer_id,
            verification_status=_OUTCOME_STATUS[outcome],
            verification_level="TIER_1" if outcome == "approved" else None,
            detail=_OUTCOME_DETAIL.get(outcome),
        )

    async def create_deposit_account(self, customer_id: str) -> DepositAccount:
        self._maybe_fail()
        if self._customer(customer_id).verification_status != "approved":
            raise AnchorKycRequired(
                400,
                "This customer does not meet the KYC requirements for this product. "
                "Required tiers: T1, T2, T3.",
            )
        self._seq += 1
        inp = self._customer_inputs[customer_id]
        acct = DepositAccount(
            id=f"fake-{self._seq}-anc_acc",
            account_name=f"{inp.first_name} {inp.last_name}",
            status="ACTIVE",
        )
        self._accounts[acct.id] = acct
        self._account_customer[acct.id] = customer_id
        return acct.model_copy()

    async def list_customer_deposit_accounts(self, customer_id: str) -> list[DepositAccount]:
        self._maybe_fail()
        return [
            a for a in self._accounts.values() if self._account_customer.get(a.id) == customer_id
        ]

    async def get_account_numbers(self, deposit_account_id: str) -> list[AccountNumber]:
        self._maybe_fail()
        acct = self._accounts.get(deposit_account_id)
        if acct is None:
            return []
        polls = self._number_polls.get(deposit_account_id, 0)
        self._number_polls[deposit_account_id] = polls + 1
        if polls < self._number_after_polls:
            return []
        digits = "".join(c for c in deposit_account_id if c.isdigit()) or "0"
        return [
            AccountNumber(
                account_number=digits.zfill(10)[-10:],
                account_name=acct.account_name,
                bank_name="PROVIDUS BANK",
                bank_code="000023",
                status="ACTIVE",
            )
        ]

    async def freeze_account(
        self, deposit_account_id: str, reason: str, *, freeze_reason: str = "OTHER"
    ) -> bool:
        """Like the sandbox: idempotent (True only when this call froze it), blocks
        money out and money in, and an unknown id is 400 "Invalid Account Id."."""
        self._maybe_fail()
        if deposit_account_id not in self._accounts:
            raise AnchorError(400, "Invalid Account Id.")
        if deposit_account_id in self.frozen:
            return False
        self.frozen[deposit_account_id] = reason
        self.frozen_destination.add(deposit_account_id)
        self.freeze_reasons[deposit_account_id] = freeze_reason
        return True

    async def unfreeze_account(self, deposit_account_id: str) -> None:
        self._maybe_fail()
        if deposit_account_id not in self._accounts:
            raise AnchorError(400, "Invalid Account Id.")
        self.frozen.pop(deposit_account_id, None)
        self.frozen_destination.discard(deposit_account_id)
        self.freeze_reasons.pop(deposit_account_id, None)

    async def get_account_freeze(self, deposit_account_id: str) -> tuple[bool, str | None]:
        self._maybe_fail()
        if deposit_account_id not in self._accounts:
            raise AnchorError(400, "Invalid Account Id.")
        return deposit_account_id in self.frozen, self.frozen.get(deposit_account_id)

    async def get_account_frozen(self, deposit_account_id: str) -> bool:
        return (await self.get_account_freeze(deposit_account_id))[0]
