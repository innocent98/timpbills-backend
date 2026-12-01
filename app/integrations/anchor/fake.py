"""In-memory Anchor fake for dev and tests. Mirrors AnchorClient's surface."""

from app.integrations.anchor.errors import (
    AnchorDuplicateReference,
    AnchorError,
    AnchorUnavailable,
)
from app.integrations.anchor.schemas import Balance, OrgAccount, TransferResult


class FakeAnchorClient:
    def __init__(self) -> None:
        self._balances: dict[str, int] = {}
        self._transfers: dict[str, TransferResult] = {}
        self._org_accounts: list[OrgAccount] = []
        self._fail_next: int | None = None
        self._fail_after_record: bool = False
        self._seq = 0

    # ── test hooks ───────────────────────────────────────────────────────
    def fail_next(self, status: int, after_record: bool = False) -> None:
        """Fail the next call. With after_record=True the next create_book_transfer
        is recorded (and balances move) first, then raises: the request reached
        Anchor but the caller saw a timeout/5xx. Other calls ignore the flag."""
        self._fail_next = status
        self._fail_after_record = after_record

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
        self._seq += 1
        failed = self._balances.get(source_account_id, 0) < amount_kobo
        result = TransferResult(
            id=f"fake-{self._seq}-anc_trsf",
            reference=reference,
            status="FAILED" if failed else "COMPLETED",
            amount_kobo=amount_kobo,
            failure_reason="INSUFFICIENT_BALANCE" if failed else None,
            kind="BOOK",
        )
        if not failed:
            self._balances[source_account_id] = (
                self._balances.get(source_account_id, 0) - amount_kobo
            )
            self._balances[destination_account_id] = (
                self._balances.get(destination_account_id, 0) + amount_kobo
            )
        self._transfers[reference] = result
        if deferred_status is not None:
            self._raise_for(deferred_status)
        return result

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
