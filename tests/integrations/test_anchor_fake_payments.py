from app.integrations.anchor.fake import FakeAnchorClient

ACCT = "17129218756850-anc_acc"


async def test_settled_payment_is_fetchable_with_settlement_and_transaction():
    f = FakeAnchorClient()
    pid = f.add_payment(ACCT, 10000)
    p = await f.get_payment(pid)
    assert p is not None
    assert p.amount_kobo == 10000 and p.fee_kobo == 0
    assert p.account_id == ACCT
    assert [s.status for s in p.settlements] == ["COMPLETED"]
    assert p.settlements[0].settled_amount_kobo == 10000
    assert p.settlement_ids == [s.id for s in p.settlements]
    txn = await f.get_transaction(f.transaction_id_for(pid))
    assert txn is not None
    assert (txn.type, txn.transaction_type, txn.direction) == (
        "NIPTransaction",
        "Settlement",
        "Credit",
    )
    assert txn.payment_id == pid and txn.account_id == ACCT
    assert (await f.get_balance(ACCT)).available_kobo == 10000


async def test_unsettled_payment_moves_no_balance_until_settled():
    f = FakeAnchorClient()
    pid = f.add_payment(ACCT, 10000, settled=False)
    p = await f.get_payment(pid)
    assert p is not None and p.settlements == [] and p.settlement_ids == []
    assert (await f.get_balance(ACCT)).available_kobo == 0
    f.settle_payment(pid)
    p = await f.get_payment(pid)
    assert p is not None and p.settlements[0].status == "COMPLETED"
    assert (await f.get_balance(ACCT)).available_kobo == 10000
    assert await f.get_transaction(f.transaction_id_for(pid)) is not None


async def test_fee_reduces_settled_amount():
    f = FakeAnchorClient()
    pid = f.add_payment(ACCT, 10000, fee_kobo=100)
    p = await f.get_payment(pid)
    assert p is not None
    assert p.settlements[0].settled_amount_kobo == 9900


async def test_add_transaction_book_debit_and_unknown_ids_are_none():
    f = FakeAnchorClient()
    tid = f.add_transaction(
        ACCT, 500, type="BookTransaction", transaction_type="Transfer", direction="Debit"
    )
    t = await f.get_transaction(tid)
    assert t is not None and t.type == "BookTransaction" and t.payment_id is None
    assert await f.get_transaction("nope") is None
    assert await f.get_payment("nope") is None


async def test_list_payments_filters_by_account_newest_first_and_size():
    f = FakeAnchorClient()
    a = f.add_payment(ACCT, 1)
    b = f.add_payment(ACCT, 2)
    f.add_payment("other-anc_acc", 3)
    assert [p.id for p in await f.list_payments(ACCT)] == [b, a]
    assert [p.id for p in await f.list_payments(ACCT, size=1)] == [b]
