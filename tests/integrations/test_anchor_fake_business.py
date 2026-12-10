"""Task B2: the business fake scripts every KYB outcome (plan 4.5)."""

from __future__ import annotations

import pytest

from app.integrations.anchor.errors import AnchorError, AnchorKycRequired
from app.integrations.anchor.fake_business import (
    AWAITED_DOCUMENT,
    OUTCOMES,
    FakeAnchorBusinessClient,
    MemoryStore,
    scripted_outcome,
)
from tests.integrations.test_anchor_business_client import BVN, ID_NUMBER, _business, _officer


async def _created(fake, outcome=None):
    desc = "Sells goods" + (f" [kyb:{outcome}]" if outcome else "")
    return await fake.create_business_customer(_business(description=desc))


@pytest.mark.parametrize("outcome", OUTCOMES)
async def test_fake_scripts_every_outcome(outcome):
    fake = FakeAnchorBusinessClient()
    c = await _created(fake, outcome)
    assert c.kyb_status == "unverified"
    await fake.start_kyb(c.id)
    got = await fake.get_business_customer(c.id)
    assert got.kyb_status == outcome
    if outcome == "awaiting_documents":
        assert [d.type for d in got.required_documents] == [AWAITED_DOCUMENT]


async def test_no_marker_means_approved():
    assert scripted_outcome("plain description") == "approved"
    assert scripted_outcome("[kyb:nonsense]") == "approved"
    fake = FakeAnchorBusinessClient()
    c = await _created(fake)
    await fake.start_kyb(c.id)
    assert (await fake.get_business_customer(c.id)).kyb_status == "approved"


async def test_awaiting_documents_then_upload_approves():
    fake = FakeAnchorBusinessClient()
    c = await _created(fake, "awaiting_documents")
    await fake.start_kyb(c.id)
    docs = await fake.list_customer_documents(c.id)
    other = next(d for d in docs if d.document_type != AWAITED_DOCUMENT)
    await fake.upload_document(c.id, other.id, file=b"x")
    assert (await fake.get_business_customer(c.id)).kyb_status == "awaiting_documents"
    awaited = next(d for d in docs if d.document_type == AWAITED_DOCUMENT)
    await fake.upload_document(c.id, awaited.id, file=b"%PDF")
    assert (await fake.get_business_customer(c.id)).kyb_status == "approved"


async def test_documents_per_registration_type():
    fake = FakeAnchorBusinessClient()
    rc = await _created(fake)
    types = {d.document_type for d in await fake.list_customer_documents(rc.id)}
    assert {"RC_NUMBER", "TIN", "CERTIFICATE_OF_INCORPORATION"} <= types
    bn = await fake.create_business_customer(_business(registration_type="Business_Name"))
    bn_docs = await fake.list_customer_documents(bn.id)
    assert {"BN_NUMBER", "CERTIFICATE_OF_BUSINESS_NAME"} <= {d.document_type for d in bn_docs}
    assert all(d.format == "TEXT" for d in bn_docs if d.document_type in ("BN_NUMBER", "TIN"))


async def test_account_only_after_approval_and_freeze_roundtrip():
    fake = FakeAnchorBusinessClient()
    c = await _created(fake, "manual_review")
    await fake.start_kyb(c.id)
    with pytest.raises(AnchorKycRequired):
        await fake.create_current_account(c.id)
    fake.set_kyb_status(c.id, "approved")
    acct = await fake.create_current_account(c.id)
    assert acct.account_number_masked.startswith("******")
    assert [a.id for a in await fake.list_customer_deposit_accounts(c.id)] == [acct.id]
    assert await fake.freeze_account(acct.id, "compliance") is True
    assert await fake.freeze_account(acct.id, "again") is False  # we did not freeze it this time
    assert await fake.get_account_freeze(acct.id) == (True, "compliance")
    await fake.unfreeze_account(acct.id)
    assert await fake.get_account_freeze(acct.id) == (False, None)


async def test_officers_add_update_remove():
    fake = FakeAnchorBusinessClient()
    c = await _created(fake)
    added = await fake.add_officer(c.id, _officer())
    await fake.update_officer(c.id, added.id, _officer())
    await fake.remove_officer(c.id, added.id)
    with pytest.raises(AnchorError):
        await fake.remove_officer(c.id, added.id)
    with pytest.raises(AnchorError):
        await fake.get_business_customer("no-such-customer")


async def test_fake_keeps_no_identity_numbers():
    store = MemoryStore()
    fake = FakeAnchorBusinessClient(store=store)
    c = await _created(fake)
    await fake.add_officer(c.id, _officer())
    dumped = "".join(store._rows.values())
    assert BVN not in dumped and ID_NUMBER not in dumped


async def test_state_is_shared_through_the_store():
    """Two fake instances on one store see one business (staging: web + worker)."""
    store = MemoryStore()
    web, worker = FakeAnchorBusinessClient(store=store), FakeAnchorBusinessClient(store=store)
    c = await _created(web, "rejected")
    await worker.start_kyb(c.id)
    assert (await web.get_business_customer(c.id)).kyb_status == "rejected"
