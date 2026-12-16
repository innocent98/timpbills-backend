import pytest

from app.integrations.anchor.errors import AnchorError, AnchorUnavailable
from app.integrations.anchor.fake import FakeAnchorClient

ACCT = "17129218756850-anc_acc"


async def test_add_inbound_completed_raises_balance_and_fetchable():
    f = FakeAnchorClient()
    f.set_balance(ACCT, 500)
    inbound_id = f.add_inbound(ACCT, 100000)
    t = await f.get_inbound_transfer(inbound_id)
    assert t is not None
    assert t.id == inbound_id
    assert t.type == "InboundNIPTransfer"
    assert t.status == "COMPLETED"
    assert t.amount_kobo == 100000
    assert t.account_id == ACCT
    assert t.source_account_name == "James Doe Smith"
    assert t.source_account_number == "8166666666"
    assert t.source_bank_name == "Paycom(opay)"
    assert t.session_id and t.reference
    assert (await f.get_balance(ACCT)).available_kobo == 100500


async def test_add_inbound_pending_does_not_move_balance():
    f = FakeAnchorClient()
    f.add_inbound(ACCT, 100000, status="PENDING")
    assert (await f.get_balance(ACCT)).available_kobo == 0


async def test_ids_are_unique():
    f = FakeAnchorClient()
    assert f.add_inbound(ACCT, 1) != f.add_inbound(ACCT, 1)


async def test_unknown_id_returns_none():
    assert await FakeAnchorClient().get_inbound_transfer("1-anc_inb_trsf") is None


async def test_list_filters_by_account_newest_first_and_size():
    f = FakeAnchorClient()
    a = f.add_inbound(ACCT, 1)
    b = f.add_inbound(ACCT, 2)
    f.add_inbound("other-anc_acc", 3)
    out = await f.list_inbound_transfers(ACCT)
    assert [t.id for t in out] == [b, a]
    assert [t.id for t in await f.list_inbound_transfers(ACCT, size=1)] == [b]
    assert await f.list_inbound_transfers("none-anc_acc") == []


async def test_fail_next_reused():
    f = FakeAnchorClient()
    f.fail_next(503)
    with pytest.raises(AnchorUnavailable):
        await f.list_inbound_transfers(ACCT)
    f.fail_next(500)
    with pytest.raises(AnchorError):
        await f.get_inbound_transfer("x")
    assert await f.list_inbound_transfers(ACCT) == []
