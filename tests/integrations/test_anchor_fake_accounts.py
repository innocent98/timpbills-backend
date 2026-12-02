"""FakeAnchorClient customer, KYC, account and account-number behaviour."""

from datetime import date

import pytest

from app.integrations.anchor.errors import (
    AnchorBvnInUse,
    AnchorEmailInUse,
    AnchorError,
    AnchorKycAlreadySubmitted,
    AnchorKycRequired,
    AnchorMasterUnfunded,
    AnchorUnavailable,
)
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.anchor.schemas import CustomerInput

DOB = date(1996, 3, 20)


def _input(n=1, user_ref=None):
    return CustomerInput(
        first_name="Test",
        last_name=f"User{n}",
        email=f"u{n}@example.com",
        phone_local=f"0701234000{n}",
        address_line1="1 Test Street",
        city="Ikeja",
        state="Lagos",
        user_ref=user_ref or f"user-{n}",
    )


async def _verified(f, n=1, bvn="22222222201"):
    c = await f.create_customer(_input(n))
    await f.verify_customer_tier2(c.id, bvn=bvn, date_of_birth=DOB, gender="Female")
    return c


async def test_default_outcome_approves_and_account_flow():
    f = FakeAnchorClient()
    c = await _verified(f)
    got = await f.get_customer(c.id)
    assert got.verification_status == "approved" and got.verification_level == "TIER_1"
    acct = await f.create_deposit_account(c.id)
    nums = await f.get_account_numbers(acct.id)
    assert len(nums) == 1
    assert (nums[0].bank_name, nums[0].bank_code) == ("PROVIDUS BANK", "000023")
    assert len(nums[0].account_number) == 10


@pytest.mark.parametrize(
    ("outcome", "status"),
    [("error", "error"), ("pending", "pending"), ("rejected_other", "rejected")],
)
async def test_set_kyc_outcome_statuses(outcome, status):
    f = FakeAnchorClient()
    f.set_kyc_outcome(outcome)
    c = await _verified(f)
    got = await f.get_customer(c.id)
    assert got.verification_status == status
    with pytest.raises(AnchorKycRequired):
        await f.create_deposit_account(c.id)


async def test_rejected_phone_detail_mentions_phone():
    f = FakeAnchorClient()
    f.set_kyc_outcome("rejected_phone")
    c = await _verified(f)
    got = await f.get_customer(c.id)
    assert got.verification_status == "rejected"
    assert got.detail and "phone" in got.detail.lower()


async def test_number_after_polls():
    f = FakeAnchorClient()
    f.number_after_polls(2)
    c = await _verified(f)
    acct = await f.create_deposit_account(c.id)
    assert await f.get_account_numbers(acct.id) == []
    assert await f.get_account_numbers(acct.id) == []
    assert len(await f.get_account_numbers(acct.id)) == 1


async def test_default_number_ready_immediately():
    f = FakeAnchorClient()
    c = await _verified(f)
    acct = await f.create_deposit_account(c.id)
    assert len(await f.get_account_numbers(acct.id)) == 1


async def test_bvn_registry_second_customer_raises():
    f = FakeAnchorClient()
    await _verified(f, 1, bvn="22222222201")
    c2 = await f.create_customer(_input(2))
    with pytest.raises(AnchorBvnInUse):
        await f.verify_customer_tier2(c2.id, bvn="22222222201", date_of_birth=DOB, gender="Male")
    assert "22222222201" in f.bvn_registry


async def test_email_uniqueness_case_insensitive():
    f = FakeAnchorClient()
    await f.create_customer(_input(1))
    dup = _input(2)
    dup.email = "U1@Example.com"
    with pytest.raises(AnchorEmailInUse):
        await f.create_customer(dup)


async def test_phone_update_ok_unverified_then_refused_after_verify():
    f = FakeAnchorClient()
    c = await f.create_customer(_input(1))
    assert (await f.update_customer_phone(c.id, "08039577694")).id == c.id
    await f.verify_customer_tier2(c.id, bvn="22222222201", date_of_birth=DOB, gender="Female")
    with pytest.raises(AnchorKycAlreadySubmitted):
        await f.update_customer_phone(c.id, "08059577667")


async def test_find_customer_matches_email_and_user_ref():
    f = FakeAnchorClient()
    c = await f.create_customer(_input(1))
    assert (await f.find_customer("U1@example.com", "user-1")).id == c.id  # type: ignore[union-attr]
    assert await f.find_customer("u1@example.com", "other-user") is None
    assert await f.find_customer("nobody@example.com", "user-1") is None


async def test_master_unfunded_and_freeze_and_fail_next():
    f = FakeAnchorClient()
    c = await f.create_customer(_input(1))
    f.set_master_unfunded(True)
    with pytest.raises(AnchorMasterUnfunded):
        await f.verify_customer_tier2(c.id, bvn="22222222201", date_of_birth=DOB, gender="Female")
    f.set_master_unfunded(False)
    await f.verify_customer_tier2(c.id, bvn="22222222201", date_of_birth=DOB, gender="Female")
    acct = await f.create_deposit_account(c.id)
    await f.freeze_account(acct.id, "account_closed")
    assert f.frozen[acct.id] == "account_closed"
    f.fail_next(503)
    with pytest.raises(AnchorUnavailable):
        await f.get_customer(c.id)
    with pytest.raises(AnchorError):
        await f.get_customer("missing")


async def test_fake_returns_copies_not_stored_state():
    f = FakeAnchorClient()
    c = await f.create_customer(_input(1))
    c.verification_status = "approved"
    got = await f.get_customer(c.id)
    assert got.verification_status == "unverified"
    got.verification_status = "approved"
    assert (await f.get_customer(c.id)).verification_status == "unverified"
    await f.verify_customer_tier2(c.id, bvn="22222222201", date_of_birth=DOB, gender="Female")
    acct = await f.create_deposit_account(c.id)
    acct.status = "CLOSED"
    assert f._accounts[acct.id].status == "ACTIVE"


async def test_list_customer_deposit_accounts():
    fake = FakeAnchorClient()
    a = await fake.create_customer(_input(1))
    b = await fake.create_customer(_input(2))
    await fake.verify_customer_tier2(a.id, bvn="22222222211", date_of_birth=DOB, gender="Male")
    assert await fake.list_customer_deposit_accounts(a.id) == []
    acct = await fake.create_deposit_account(a.id)
    assert [x.id for x in await fake.list_customer_deposit_accounts(a.id)] == [acct.id]
    assert await fake.list_customer_deposit_accounts(b.id) == []
