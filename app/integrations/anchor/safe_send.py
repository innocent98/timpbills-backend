"""Lookup-before-send transfers: the double-payout guard.

A timeout or 5xx on a create does NOT mean Anchor did not move the money. So we
never blindly re-send: every attempt n uses a deterministic reference
`{base}-a{n}`, and before creating we always look that reference up. A new
attempt is only created when the previous one is provably FAILED and retryable.
"""

from typing import Protocol

from app.integrations.anchor.errors import AnchorDuplicateReference, AnchorUnavailable
from app.integrations.anchor.schemas import TransferResult


class _TransferClient(Protocol):
    """The slice of AnchorClient / FakeAnchorClient this helper needs."""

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


# A retry cannot succeed for these; return the FAILED result to the caller.
NON_RETRYABLE_REASONS = frozenset(
    {"INSUFFICIENT_BALANCE", "ACCOUNT_FROZEN", "ACCOUNT_FROZEN_DESTINATION"}
)


async def send_book_transfer_safely(
    client: _TransferClient,
    *,
    base_reference: str,
    source_account_id: str,
    destination_account_id: str,
    amount_kobo: int,
    reason: str,
    max_attempts: int = 3,
) -> TransferResult:
    last_failed: TransferResult | None = None
    for n in range(1, max_attempts + 1):
        reference = f"{base_reference}-a{n}"
        existing = await client.get_transfer_by_reference(reference)
        if existing is None:
            existing = await _create_or_resolve(
                client,
                reference=reference,
                source_account_id=source_account_id,
                destination_account_id=destination_account_id,
                amount_kobo=amount_kobo,
                reason=reason,
            )
        # PENDING / COMPLETED / REVERSED: never send attempt n+1 while n is live.
        if existing.status != "FAILED":
            return existing
        if existing.failure_reason in NON_RETRYABLE_REASONS:
            return existing
        last_failed = existing
    assert last_failed is not None  # max_attempts >= 1
    return last_failed


async def _create_or_resolve(
    client: _TransferClient,
    *,
    reference: str,
    source_account_id: str,
    destination_account_id: str,
    amount_kobo: int,
    reason: str,
) -> TransferResult:
    try:
        return await client.create_book_transfer(
            reference=reference,
            source_account_id=source_account_id,
            destination_account_id=destination_account_id,
            amount_kobo=amount_kobo,
            reason=reason,
        )
    except AnchorUnavailable:
        # Outcome unknown: the request may have landed. Ask Anchor by reference.
        # If the lookup itself is unavailable it propagates (caller leaves the
        # tx processing for the reconciler). Absent => safe to report unavailable.
        found = await client.get_transfer_by_reference(reference)
        if found is None:
            raise
        return found
    except AnchorDuplicateReference:
        found = await client.get_transfer_by_reference(reference)
        if found is None:
            raise
        return found
