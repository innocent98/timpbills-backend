"""Lookup-before-send transfers: the double-payout guard.

A timeout or 5xx on a create does NOT mean Anchor did not move the money. So we
never blindly re-send: every attempt n uses a deterministic reference
`{base}-a{n}`, and before creating we always look that reference up. A new
attempt is only created when the previous one is provably FAILED and retryable.
"""

from collections.abc import Awaitable, Callable
from typing import Protocol

from app.integrations.anchor.errors import (
    AnchorDuplicateReference,
    AnchorError,
    AnchorReferenceConflict,
    AnchorSendUnknown,
    AnchorUnavailable,
)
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

    async def create_nip_transfer(
        self,
        *,
        source_account_id: str,
        counterparty_id: str,
        amount_kobo: int,
        reference: str,
        reason: str,
    ) -> TransferResult: ...

    async def get_transfer_by_reference(self, reference: str) -> TransferResult | None: ...


# A retry cannot succeed for these; return the FAILED result to the caller.
NON_RETRYABLE_REASONS = frozenset(
    {"INSUFFICIENT_BALANCE", "ACCOUNT_FROZEN", "ACCOUNT_FROZEN_DESTINATION"}
)


def _owned(found: TransferResult, reference: str, amount_kobo: int) -> TransferResult:
    """A transfer found by reference must match what we asked for; otherwise it
    belongs to someone else and returning it would report a payout that never
    happened for this request."""
    if found.amount_kobo != amount_kobo:
        raise AnchorReferenceConflict(0, f"reference {reference} exists with a different amount")
    return found


async def send_book_transfer_safely(
    client: _TransferClient,
    *,
    base_reference: str,
    source_account_id: str,
    destination_account_id: str,
    amount_kobo: int,
    reason: str,
    max_attempts: int = 3,
    start_attempt: int = 1,
) -> TransferResult:
    """Returns the result with `attempt` set to the attempt number used.

    Raises AnchorSendUnknown only when a create was attempted and neither it nor
    the follow-up lookup answered. A plain AnchorUnavailable means nothing was
    sent (the pre-create lookup failed). `start_attempt` lets a long-lived retry
    row skip looking up every old attempt."""

    def create(reference: str) -> Awaitable[TransferResult]:
        return client.create_book_transfer(
            reference=reference,
            source_account_id=source_account_id,
            destination_account_id=destination_account_id,
            amount_kobo=amount_kobo,
            reason=reason,
        )

    return await _send_safely(
        client,
        create,
        base_reference=base_reference,
        amount_kobo=amount_kobo,
        max_attempts=max_attempts,
        start_attempt=start_attempt,
    )


async def send_nip_transfer_safely(
    client: _TransferClient,
    *,
    base_reference: str,
    source_account_id: str,
    counterparty_id: str,
    amount_kobo: int,
    reason: str,
    max_attempts: int = 1,
    start_attempt: int = 1,
) -> TransferResult:
    """The NIP twin of send_book_transfer_safely, with the same guarantees.
    `max_attempts` defaults to 1: a NIP transfer is never re-created on its own
    (a FAILED one is final; an unknown one is left to the sweep)."""

    def create(reference: str) -> Awaitable[TransferResult]:
        return client.create_nip_transfer(
            reference=reference,
            source_account_id=source_account_id,
            counterparty_id=counterparty_id,
            amount_kobo=amount_kobo,
            reason=reason,
        )

    return await _send_safely(
        client,
        create,
        base_reference=base_reference,
        amount_kobo=amount_kobo,
        max_attempts=max_attempts,
        start_attempt=start_attempt,
    )


async def _send_safely(
    client: _TransferClient,
    create: Callable[[str], Awaitable[TransferResult]],
    *,
    base_reference: str,
    amount_kobo: int,
    max_attempts: int,
    start_attempt: int,
) -> TransferResult:
    """The shared lookup-before-create loop. `create(reference)` performs the
    kind-specific create call."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    if start_attempt < 1:
        raise ValueError("start_attempt must be >= 1")
    last_failed: TransferResult | None = None
    for n in range(start_attempt, start_attempt + max_attempts):
        reference = f"{base_reference}-a{n}"
        existing = await client.get_transfer_by_reference(reference)
        if existing is not None:
            existing = _owned(existing, reference, amount_kobo)
        else:
            existing = await _create_or_resolve(
                client, create, reference=reference, amount_kobo=amount_kobo
            )
        existing = existing.model_copy(update={"attempt": n})
        # PENDING / COMPLETED / REVERSED: never send attempt n+1 while n is live.
        if existing.status != "FAILED":
            return existing
        if existing.failure_reason in NON_RETRYABLE_REASONS:
            return existing
        last_failed = existing
    assert last_failed is not None  # loop ran at least once
    return last_failed


async def _create_or_resolve(
    client: _TransferClient,
    create: Callable[[str], Awaitable[TransferResult]],
    *,
    reference: str,
    amount_kobo: int,
) -> TransferResult:
    try:
        return await create(reference)
    except AnchorDuplicateReference as exc:
        # A transfer with this reference exists; if we cannot see it the outcome
        # is unknown, not a definite failure.
        found = await _lookup_after_create(client, reference)
        if found is None:
            raise AnchorSendUnknown(exc.status, exc.detail) from exc
        return _owned(found, reference, amount_kobo)
    except AnchorError as exc:
        # Unknown outcome: transport trouble, 502/503/504 (AnchorUnavailable) or
        # any other 5xx / 408 the request may have landed behind. Other 4xx
        # (incl. 429) mean Anchor rejected the request: propagate as-is.
        if not (isinstance(exc, AnchorUnavailable) or exc.status >= 500 or exc.status == 408):
            raise
        found = await _lookup_after_create(client, reference)
        if found is not None:
            return _owned(found, reference, amount_kobo)
        raise AnchorSendUnknown(exc.status, exc.detail) from exc


async def _lookup_after_create(client: _TransferClient, reference: str) -> TransferResult | None:
    """The follow-up lookup after a create was attempted. If it cannot answer
    either, the outcome is unknown (the caller leaves it for the reconciler)."""
    try:
        return await client.get_transfer_by_reference(reference)
    except AnchorError as exc:
        raise AnchorSendUnknown(exc.status, exc.detail) from exc
