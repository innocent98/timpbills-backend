"""The fake card product (plan virtual cards, Task C1): scripted outcomes the
card services are tested against, and the factory and settings that pick it."""

import pytest

from app.core.config import Settings, settings
from app.integrations.anchor import factory
from app.integrations.anchor.cards import AnchorCardClient
from app.integrations.anchor.errors import AnchorError, AnchorUnavailable
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.anchor.fake_cards_state import RedisCardState

ACCOUNT = "fake-dep-1"
CUSTOMER = "fake-cst-1"


@pytest.fixture
def fake():
    f = FakeAnchorClient()
    f.add_deposit_account(ACCOUNT)
    f.set_balance(ACCOUNT, 1_000_000)
    return f


async def _card(fake, desc="tb:card-1"):
    return await fake.create_card(CUSTOMER, ACCOUNT, "VIRTUAL_PREPAID_TEST", desc)


async def test_create_is_active_by_default_with_last4_only(fake):
    card = await _card(fake)
    assert card.status == "ACTIVE"
    assert card.last4 and len(card.last4) == 4
    assert card.masked_pan.endswith(card.last4)
    assert sum(ch.isdigit() for ch in card.masked_pan) <= 10
    assert card.available_kobo == 0


async def test_pending_then_activated(fake):
    fake.card_create_outcome("PENDING")
    card = await _card(fake)
    assert (await fake.get_card(card.id)).status == "PENDING"
    fake.activate_card(card.id)
    assert (await fake.get_card(card.id)).status == "ACTIVE"


async def test_fake_scripts_fail_and_timeout(fake):
    # Refused: nothing is created.
    fake.card_fail_next(400)
    with pytest.raises(AnchorError) as refused:
        await _card(fake)
    assert not isinstance(refused.value, AnchorUnavailable)
    assert fake.card_calls == []
    # Timeout after Anchor made the card: found by description, not lost.
    fake.card_fail_next(504, after_record=True)
    with pytest.raises(AnchorUnavailable):
        await _card(fake, "tb:card-2")
    found = await fake.find_card_by_description(CUSTOMER, "tb:card-2")
    assert found is not None
    # Plain timeout before Anchor: nothing made.
    fake.card_fail_next(503)
    with pytest.raises(AnchorUnavailable):
        await _card(fake, "tb:card-3")
    assert await fake.find_card_by_description(CUSTOMER, "tb:card-3") is None


async def test_fund_moves_deposit_to_card(fake):
    card = await _card(fake)
    t = await fake.create_card_transfer("fund", card.id, ACCOUNT, 50_000, "ref-1")
    assert t.status == "COMPLETED" and t.direction == "fund"
    assert fake.card_balance(card.id) == 50_000
    assert (await fake.get_balance(ACCOUNT)).available_kobo == 950_000
    assert (await fake.get_card_transfer_by_reference("ref-1")).id == t.id
    assert (await fake.get_card_transfer(t.id)).reference == "ref-1"


async def test_pending_transfer_moves_nothing_until_settled(fake):
    card = await _card(fake)
    fake.card_transfer_outcome("PENDING")
    t = await fake.create_card_transfer("fund", card.id, ACCOUNT, 50_000, "ref-1")
    assert t.status == "PENDING"
    assert fake.card_balance(card.id) == 0
    done = fake.settle_card_transfer("ref-1", "COMPLETED")
    assert done.status == "COMPLETED"
    assert fake.card_balance(card.id) == 50_000


async def test_failed_transfer_moves_nothing(fake):
    card = await _card(fake)
    fake.card_transfer_outcome("FAILED", "SYSTEM_ERROR")
    t = await fake.create_card_transfer("fund", card.id, ACCOUNT, 50_000, "ref-1")
    assert (t.status, t.failure_reason) == ("FAILED", "SYSTEM_ERROR")
    assert fake.card_balance(card.id) == 0
    assert (await fake.get_balance(ACCOUNT)).available_kobo == 1_000_000


async def test_fund_refused_when_short_frozen_or_card_inactive(fake):
    card = await _card(fake)
    t = await fake.create_card_transfer("fund", card.id, ACCOUNT, 2_000_000, "r1")
    assert (t.status, t.failure_reason) == ("FAILED", "INSUFFICIENT_BALANCE")
    await fake.freeze_card(card.id)
    t = await fake.create_card_transfer("fund", card.id, ACCOUNT, 100, "r2")
    assert (t.status, t.failure_reason) == ("FAILED", "CARD_NOT_ACTIVE")


async def test_unfund_from_frozen_card_returns_money(fake):
    card = await _card(fake)
    await fake.create_card_transfer("fund", card.id, ACCOUNT, 50_000, "r1")
    await fake.freeze_card(card.id)
    t = await fake.create_card_transfer("unfund", card.id, ACCOUNT, 50_000, "r2")
    assert t.status == "COMPLETED"
    assert fake.card_balance(card.id) == 0
    assert (await fake.get_balance(ACCOUNT)).available_kobo == 1_000_000


async def test_transfer_timeout_after_record_found_by_reference(fake):
    card = await _card(fake)
    fake.card_transfer_fail_next(504, after_record=True)
    with pytest.raises(AnchorUnavailable):
        await fake.create_card_transfer("fund", card.id, ACCOUNT, 50_000, "r1")
    found = await fake.get_card_transfer_by_reference("r1")
    assert found is not None and found.status == "COMPLETED"
    with pytest.raises(AnchorError):  # the same reference is never moved twice
        await fake.create_card_transfer("fund", card.id, ACCOUNT, 50_000, "r1")
    assert fake.card_balance(card.id) == 50_000


async def test_unfreeze_refused_stays_inactive(fake):
    card = await _card(fake)
    await fake.freeze_card(card.id)
    fake.card_refuse_unfreeze(card.id)
    assert (await fake.unfreeze_card(card.id)).status == "INACTIVE"


async def test_payments_move_card_balance(fake):
    card = await _card(fake)
    fake.set_card_balance(card.id, 100_000)
    p = fake.add_card_payment(card.id, 30_000)
    assert fake.card_balance(card.id) == 70_000
    fake.update_card_payment(p.id, "REVERSED")
    assert fake.card_balance(card.id) == 100_000
    declined = fake.add_card_payment(card.id, 500_000, status="DECLINED", decline_reason="NSF")
    assert fake.card_balance(card.id) == 100_000
    rows = await fake.list_card_payments(card.id)
    assert [r.id for r in rows] == [declined.id, p.id]
    assert (await fake.get_card_payment(p.id)).status == "REVERSED"


async def test_reveal_token_is_opaque_and_counted(fake):
    card = await _card(fake)
    token = await fake.create_reveal_token(card.id)
    assert token.expires_in_seconds == 300
    assert token.token.get_secret_value() not in repr(token)
    assert fake.reveal_tokens_issued == 1


async def test_cancel(fake):
    card = await _card(fake)
    await fake.cancel_card(card.id)
    assert (await fake.get_card(card.id)).status == "CANCELLED"


def test_factory_selects_fake_cards_in_dev(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "FORCE_FAKE_PROVIDERS", True)
    assert factory.select_anchor_card_client() is factory.get_fake_anchor()


def test_factory_cards_fake_flag_on_staging(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "staging")
    monkeypatch.setattr(settings, "FORCE_FAKE_PROVIDERS", False)
    monkeypatch.setattr(settings, "ANCHOR_API_KEY", "placeholder-key")
    monkeypatch.setattr(settings, "ANCHOR_CARDS_FAKE", False)
    assert isinstance(factory.select_anchor_card_client(), AnchorCardClient)
    monkeypatch.setattr(settings, "ANCHOR_CARDS_FAKE", True)
    monkeypatch.setattr(factory, "_shared_cards_fake", None)
    chosen = factory.select_anchor_card_client()
    # Not the in-memory dev fake: the shared one, card state in Redis.
    assert chosen is not factory.get_fake_anchor()
    assert chosen is factory.shared_fake_cards()
    assert isinstance(chosen._card_state, RedisCardState)


@pytest.mark.parametrize("env", ["production", "prod", "live"])
def test_settings_refuse_fake_cards_in_production(env):
    with pytest.raises(ValueError, match="ANCHOR_CARDS_FAKE"):
        Settings._refuse_fake_cards_outside_staging(
            settings.model_copy(update={"ENVIRONMENT": env, "ANCHOR_CARDS_FAKE": True})
        )


def test_settings_allow_fake_cards_on_staging():
    ok = settings.model_copy(update={"ENVIRONMENT": "staging", "ANCHOR_CARDS_FAKE": True})
    assert Settings._refuse_fake_cards_outside_staging(ok) is ok
