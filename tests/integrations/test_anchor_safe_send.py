import pytest

from app.integrations.anchor.errors import (
    AnchorDuplicateReference,
    AnchorError,
    AnchorReferenceConflict,
    AnchorUnavailable,
)
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.anchor.safe_send import send_book_transfer_safely
from app.integrations.anchor.schemas import TransferResult

KW = {
    "base_reference": "tx1",
    "source_account_id": "a",
    "destination_account_id": "b",
    "amount_kobo": 100,
    "reason": "t",
}


def _seed(f: FakeAnchorClient, ref: str, status: str, reason: str | None = None) -> None:
    f._transfers[ref] = TransferResult(
        id=f"seed-{ref}",
        reference=ref,
        status=status,
        amount_kobo=100,
        failure_reason=reason,
        kind="BOOK",
    )


async def test_first_attempt_success():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    res = await send_book_transfer_safely(f, **KW)
    assert res.status == "COMPLETED" and res.reference == "tx1-a1"


async def test_timeout_then_found_returns_existing_no_second_send():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    f.fail_next(503, after_record=True)
    res = await send_book_transfer_safely(f, **KW)
    assert res.status == "COMPLETED" and res.reference == "tx1-a1"
    assert list(f._transfers) == ["tx1-a1"]
    assert (await f.get_balance("a")).available_kobo == 900


async def test_timeout_and_absent_raises_unavailable():
    class UnrecordedTimeout(FakeAnchorClient):
        """Create times out WITHOUT reaching Anchor (nothing recorded)."""

        creates = 0

        async def create_book_transfer(self, **kw):
            self.creates += 1
            raise AnchorUnavailable(503, "HTTP 503")

    f = UnrecordedTimeout()
    f.set_balance("a", 1000)
    with pytest.raises(AnchorUnavailable):
        await send_book_transfer_safely(f, **KW)
    assert f.creates == 1
    assert f._transfers == {}


async def test_existing_pending_not_resent():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    _seed(f, "tx1-a1", "PENDING")
    res = await send_book_transfer_safely(f, **KW)
    assert res.status == "PENDING" and list(f._transfers) == ["tx1-a1"]


async def test_existing_reversed_not_resent():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    _seed(f, "tx1-a1", "REVERSED")
    res = await send_book_transfer_safely(f, **KW)
    assert res.status == "REVERSED" and list(f._transfers) == ["tx1-a1"]


@pytest.mark.parametrize(
    "reason", ["INSUFFICIENT_BALANCE", "ACCOUNT_FROZEN", "ACCOUNT_FROZEN_DESTINATION"]
)
async def test_non_retryable_failure_not_retried(reason):
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    _seed(f, "tx1-a1", "FAILED", reason)
    res = await send_book_transfer_safely(f, **KW)
    assert res.status == "FAILED" and res.failure_reason == reason
    assert list(f._transfers) == ["tx1-a1"]


async def test_insufficient_balance_not_retried():
    f = FakeAnchorClient()
    f.set_balance("a", 10)
    res = await send_book_transfer_safely(f, **KW)
    assert res.failure_reason == "INSUFFICIENT_BALANCE"
    assert list(f._transfers) == ["tx1-a1"]


async def test_duplicate_reference_resolves_by_lookup():
    class RacyClient(FakeAnchorClient):
        """Lookup misses once, then create hits a duplicate (concurrent sender)."""

        def __init__(self) -> None:
            super().__init__()
            self._lookups = 0

        async def get_transfer_by_reference(self, reference):
            self._lookups += 1
            if self._lookups == 1:
                return None
            return await super().get_transfer_by_reference(reference)

        async def create_book_transfer(self, **kw):
            _seed(self, kw["reference"], "COMPLETED")
            return await super().create_book_transfer(**kw)

    f = RacyClient()
    f.set_balance("a", 1000)
    res = await send_book_transfer_safely(f, **KW)
    assert res.id == "seed-tx1-a1" and res.status == "COMPLETED"


async def test_duplicate_but_lookup_none_is_unknown_outcome():
    class Odd(FakeAnchorClient):
        async def create_book_transfer(self, **kw):
            raise AnchorDuplicateReference(400, "dup")

    with pytest.raises(AnchorUnavailable) as ei:
        await send_book_transfer_safely(Odd(), **KW)
    assert isinstance(ei.value.__cause__, AnchorDuplicateReference)


async def test_retryable_failure_uses_next_reference():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    _seed(f, "tx1-a1", "FAILED", "SOME_GENERIC_ERROR")
    res = await send_book_transfer_safely(f, **KW)
    assert res.reference == "tx1-a2" and res.status == "COMPLETED"


async def test_all_attempts_failed_returns_last_failed_without_extra_send():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    for n in (1, 2, 3):
        _seed(f, f"tx1-a{n}", "FAILED", "GENERIC")
    res = await send_book_transfer_safely(f, **KW)
    assert res.reference == "tx1-a3" and res.status == "FAILED"
    assert len(f._transfers) == 3


async def test_timeout_on_second_attempt_resolved_by_lookup():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    _seed(f, "tx1-a1", "FAILED", "GENERIC")
    f.fail_next(503, after_record=True)
    res = await send_book_transfer_safely(f, **KW)
    assert res.reference == "tx1-a2" and res.status == "COMPLETED"
    assert sorted(f._transfers) == ["tx1-a1", "tx1-a2"]
    assert (await f.get_balance("a")).available_kobo == 900


async def test_duplicate_resolving_to_failed_goes_through_retry_logic():
    class DupOnA1(FakeAnchorClient):
        """-a1 is invisible to the first lookup, then create reports a duplicate
        and the follow-up lookup returns a retryable FAILED transfer."""

        def __init__(self) -> None:
            super().__init__()
            self.hidden = True

        async def get_transfer_by_reference(self, reference):
            if reference == "tx1-a1" and self.hidden:
                self.hidden = False
                return None
            return await super().get_transfer_by_reference(reference)

        async def create_book_transfer(self, **kw):
            if kw["reference"] == "tx1-a1":
                raise AnchorDuplicateReference(400, "dup")
            return await super().create_book_transfer(**kw)

    f = DupOnA1()
    f.set_balance("a", 1000)
    _seed(f, "tx1-a1", "FAILED", "GENERIC")
    res = await send_book_transfer_safely(f, **KW)
    assert res.reference == "tx1-a2" and res.status == "COMPLETED"


async def test_max_attempts_below_one_rejected():
    with pytest.raises(ValueError):
        await send_book_transfer_safely(FakeAnchorClient(), max_attempts=0, **KW)


async def test_500_after_record_resolved_by_lookup_no_second_send():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    f.fail_next(500, after_record=True)
    res = await send_book_transfer_safely(f, **KW)
    assert res.reference == "tx1-a1" and res.status == "COMPLETED"
    assert list(f._transfers) == ["tx1-a1"]
    assert (await f.get_balance("a")).available_kobo == 900


async def test_500_unrecorded_raises_unavailable_chained():
    class Plain500(FakeAnchorClient):
        async def create_book_transfer(self, **kw):
            raise AnchorError(500, "HTTP 500")

    f = Plain500()
    with pytest.raises(AnchorUnavailable) as ei:
        await send_book_transfer_safely(f, **KW)
    assert isinstance(ei.value.__cause__, AnchorError)
    assert f._transfers == {}


async def test_422_propagates_as_plain_anchor_error():
    class Reject(FakeAnchorClient):
        async def create_book_transfer(self, **kw):
            raise AnchorError(422, "bad")

    with pytest.raises(AnchorError) as ei:
        await send_book_transfer_safely(Reject(), **KW)
    assert not isinstance(ei.value, AnchorUnavailable)


def _seed_other_amount(f: FakeAnchorClient, ref: str) -> None:
    f._transfers[ref] = TransferResult(
        id="other", reference=ref, status="COMPLETED", amount_kobo=999, kind="BOOK"
    )


async def test_prelookup_amount_mismatch_raises_conflict():
    f = FakeAnchorClient()
    _seed_other_amount(f, "tx1-a1")
    with pytest.raises(AnchorReferenceConflict) as ei:
        await send_book_transfer_safely(f, **KW)
    assert "tx1-a1" in ei.value.detail


async def test_post_timeout_lookup_amount_mismatch_raises_conflict():
    class Timeout(FakeAnchorClient):
        looked = 0

        async def get_transfer_by_reference(self, reference):
            self.looked += 1
            return None if self.looked == 1 else await super().get_transfer_by_reference(reference)

        async def create_book_transfer(self, **kw):
            _seed_other_amount(self, kw["reference"])
            raise AnchorUnavailable(503, "HTTP 503")

    with pytest.raises(AnchorReferenceConflict):
        await send_book_transfer_safely(Timeout(), **KW)


async def test_duplicate_lookup_amount_mismatch_raises_conflict():
    class Dup(FakeAnchorClient):
        looked = 0

        async def get_transfer_by_reference(self, reference):
            self.looked += 1
            return None if self.looked == 1 else await super().get_transfer_by_reference(reference)

        async def create_book_transfer(self, **kw):
            _seed_other_amount(self, kw["reference"])
            raise AnchorDuplicateReference(400, "dup")

    with pytest.raises(AnchorReferenceConflict):
        await send_book_transfer_safely(Dup(), **KW)
