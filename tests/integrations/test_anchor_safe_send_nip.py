import pytest

from app.integrations.anchor.errors import AnchorSendUnknown
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.anchor.safe_send import send_nip_transfer_safely
from app.integrations.anchor.schemas import TransferResult

KW = {
    "base_reference": "tx1-n",
    "source_account_id": "a",
    "counterparty_id": "cp1",
    "amount_kobo": 100,
    "reason": "t",
}


async def test_nip_safe_send_looks_up_before_create():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    f._transfers["tx1-n-a1"] = TransferResult(
        id="seed-1", reference="tx1-n-a1", status="PENDING", amount_kobo=100, kind="NIP"
    )
    res = await send_nip_transfer_safely(f, **KW)
    assert res.id == "seed-1" and res.status == "PENDING"
    assert res.attempt == 1
    # nothing was created: the balance did not move
    assert (await f.get_balance("a")).available_kobo == 1000


async def test_nip_safe_send_creates_when_absent_and_does_not_retry_by_default():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    res = await send_nip_transfer_safely(f, **KW)
    assert res.reference == "tx1-n-a1" and res.kind == "NIP"
    assert list(f._transfers) == ["tx1-n-a1"]


async def test_nip_safe_send_failed_is_returned_with_one_attempt():
    f = FakeAnchorClient()
    res = await send_nip_transfer_safely(f, **KW)  # no balance
    assert res.status == "FAILED" and res.failure_reason == "INSUFFICIENT_BALANCE"
    assert list(f._transfers) == ["tx1-n-a1"]


async def test_nip_safe_send_unknown_raises_send_unknown():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    f.fail_next_nip_create(503)  # the request never lands; the lookup finds nothing
    with pytest.raises(AnchorSendUnknown):
        await send_nip_transfer_safely(f, **KW)
    assert (await f.get_balance("a")).available_kobo == 1000


async def test_nip_safe_send_timeout_after_record_finds_existing():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    f.fail_next_nip_create(503, after_record=True)
    res = await send_nip_transfer_safely(f, **KW)
    assert res.reference == "tx1-n-a1" and res.status == "PENDING"
    assert list(f._transfers) == ["tx1-n-a1"]
