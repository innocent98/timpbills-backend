from app.integrations.anchor.fake import FakeAnchorClient


async def _send(f, ref, src="a", dst="b", amount=100):
    return await f.create_book_transfer(
        source_account_id=src,
        destination_account_id=dst,
        amount_kobo=amount,
        reference=ref,
        reason="t",
    )


async def test_create_records_parties_and_get_by_id():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    res = await _send(f, "r1")
    assert (res.source_account_id, res.destination_account_id) == ("a", "b")
    got = await f.get_transfer(res.id)
    assert got == res


async def test_get_transfer_unknown_is_none():
    assert await FakeAnchorClient().get_transfer("nope") is None


async def test_frozen_source_failed():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    f.freeze("a")
    res = await _send(f, "r1")
    assert res.status == "FAILED" and res.failure_reason == "ACCOUNT_FROZEN"
    assert (await f.get_balance("a")).available_kobo == 1000
    assert (await f.get_balance("b")).available_kobo == 0
    f.unfreeze("a")
    assert (await _send(f, "r2")).status == "COMPLETED"


async def test_frozen_destination_still_credits_not_blocked_by_source_rule():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    f.freeze("b")
    assert (await _send(f, "r1")).status == "COMPLETED"
