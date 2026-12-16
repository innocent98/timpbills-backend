import pytest

from app.core.config import settings
from app.integrations.anchor import factory
from app.integrations.anchor.errors import AnchorDuplicateReference, AnchorUnavailable
from app.integrations.anchor.fake import FakeAnchorClient

KW = {"source_account_id": "a", "destination_account_id": "b", "reason": "t"}


async def test_book_transfer_moves_balance():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    res = await f.create_book_transfer(amount_kobo=400, reference="r1", **KW)
    assert res.status == "COMPLETED"
    assert (await f.get_balance("a")).available_kobo == 600
    assert (await f.get_balance("b")).available_kobo == 400
    assert (await f.get_transfer_by_reference("r1")) == res


async def test_duplicate_reference_raises():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    await f.create_book_transfer(amount_kobo=1, reference="r1", **KW)
    with pytest.raises(AnchorDuplicateReference):
        await f.create_book_transfer(amount_kobo=1, reference="r1", **KW)


async def test_insufficient_balance_gives_failed_result():
    f = FakeAnchorClient()
    f.set_balance("a", 100)
    res = await f.create_book_transfer(amount_kobo=500, reference="r2", **KW)
    assert res.status == "FAILED" and res.failure_reason == "INSUFFICIENT_BALANCE"
    assert (await f.get_balance("a")).available_kobo == 100


async def test_fail_next_503_raises_once():
    f = FakeAnchorClient()
    f.fail_next(503)
    with pytest.raises(AnchorUnavailable):
        await f.get_balance("a")
    assert (await f.get_balance("a")).available_kobo == 0


async def test_unknown_reference_is_none():
    assert await FakeAnchorClient().get_transfer_by_reference("x") is None


def test_factory_fake_in_test_env(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "FORCE_FAKE_PROVIDERS", False)
    monkeypatch.setattr(settings, "ANCHOR_API_KEY", None)
    assert factory.select_anchor_client() is factory.get_fake_anchor()
    factory.reset_fake_anchor()
    assert isinstance(factory.get_fake_anchor(), FakeAnchorClient)


def test_factory_real_in_prod_and_force_fake_rejected(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "FORCE_FAKE_PROVIDERS", False)
    monkeypatch.setattr(settings, "ANCHOR_API_KEY", "k")
    assert not isinstance(factory.select_anchor_client(), FakeAnchorClient)
    monkeypatch.setattr(settings, "FORCE_FAKE_PROVIDERS", True)
    with pytest.raises(factory.FakeAnchorInEligibleEnvError):
        factory.select_anchor_client()


async def test_fail_next_after_record_records_then_raises():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    f.fail_next(503, after_record=True)
    with pytest.raises(AnchorUnavailable):
        await f.create_book_transfer(amount_kobo=100, reference="r9", **KW)
    found = await f.get_transfer_by_reference("r9")
    assert found is not None and found.status == "COMPLETED"
    assert (await f.get_balance("a")).available_kobo == 900
    # one-shot: a second create does not raise
    res = await f.create_book_transfer(amount_kobo=100, reference="r10", **KW)
    assert res.status == "COMPLETED"
    assert f._fail_after_record is False


async def test_after_record_flag_cleared_even_on_duplicate():
    f = FakeAnchorClient()
    f.set_balance("a", 1000)
    await f.create_book_transfer(amount_kobo=1, reference="r1", **KW)
    f.fail_next(503, after_record=True)
    with pytest.raises(AnchorDuplicateReference):
        await f.create_book_transfer(amount_kobo=1, reference="r1", **KW)
    assert f._fail_after_record is False
    res = await f.create_book_transfer(amount_kobo=1, reference="r2", **KW)
    assert res.status == "COMPLETED"


async def test_fail_next_404_on_lookup_returns_none():
    f = FakeAnchorClient()
    f.fail_next(404)
    assert await f.get_transfer_by_reference("x") is None
