"""The staging card fake shares its state through Redis (ANCHOR_CARDS_FAKE).

Staging runs several gunicorn workers and Celery processes; each builds its
own ``FakeAnchorClient``. Each "process" here is a fake client on its own
Redis connection to one fakeredis server, which is what they share on staging.
"""

from decimal import Decimal

import fakeredis
import pytest

from app.db.models.card import Card
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.anchor.fake_cards_state import (
    MemoryCardState,
    RedisCardState,
    card_from_row,
    reveal_key,
)
from app.integrations.anchor.schemas import AnchorCard
from app.services import card_funding_service as cfs
from app.services import card_service as cs
from app.services.card_funding_service import CardFundingService
from app.services.card_service import CardService

# The fixture in test_card_service (settings, book transfer delay) applies here.
from tests.services.test_card_service import _env, _make, _user  # noqa: F401

ACCOUNT = "dep-shared-1"
CUSTOMER = "cst-shared-1"


@pytest.fixture
def server():
    return fakeredis.FakeServer()


def _process(server, rebuild=None) -> FakeAnchorClient:
    redis = fakeredis.FakeRedis(server=server, decode_responses=True)
    return FakeAnchorClient(card_state=RedisCardState(redis, rebuild=rebuild))


async def _card(fake, desc="tb:shared-1"):
    return await fake.create_card(CUSTOMER, ACCOUNT, "NAIRA_VIRTUAL_TEST", desc)


def test_memory_is_the_default():
    assert isinstance(FakeAnchorClient()._card_state, MemoryCardState)


async def test_a_card_made_in_one_process_is_seen_by_another(server):
    a, b = _process(server), _process(server)
    card = await _card(a)
    seen = await b.get_card(card.id)
    assert seen is not None and seen.status == "ACTIVE" and seen.last4 == card.last4
    assert await b.find_card_by_description(CUSTOMER, "tb:shared-1") == seen
    await b.freeze_card(card.id)
    assert (await a.get_card(card.id)).status == "INACTIVE"


async def test_fund_in_another_process_and_survive_a_restart(server):
    a, b = _process(server), _process(server)
    card = await _card(a)
    t = await b.create_card_transfer("fund", card.id, ACCOUNT, 5_000_00, "ref-fund-1")
    assert t.status == "COMPLETED"
    assert (await a.get_card(card.id)).available_kobo == 5_000_00
    assert (await a.get_card_transfer_by_reference("ref-fund-1")) == t
    assert (await a.get_card_transfer(t.id)) == t
    with pytest.raises(Exception, match="Reference already exists"):
        await a.create_card_transfer("fund", card.id, ACCOUNT, 100, "ref-fund-1")
    restarted = _process(server)
    assert (await restarted.get_card(card.id)).available_kobo == 5_000_00
    await restarted.create_card_transfer("unfund", card.id, ACCOUNT, 2_000_00, "ref-unfund-1")
    assert (await b.get_card(card.id)).available_kobo == 3_000_00


async def test_ids_do_not_collide_across_processes(server):
    a, b = _process(server), _process(server)
    one, two = await _card(a, "tb:x"), await _card(b, "tb:y")
    assert one.id != two.id


async def test_payments_are_shared_and_newest_first(server):
    a, b = _process(server), _process(server)
    card = await _card(a)
    await a.create_card_transfer("fund", card.id, ACCOUNT, 10_000, "ref-p")
    first = a.add_card_payment(card.id, 1_000)
    second = b.add_card_payment(card.id, 2_000)
    rows = await b.list_card_payments(card.id)
    assert [p.id for p in rows] == [second.id, first.id]
    assert (await a.get_card(card.id)).available_kobo == 7_000


async def test_missing_card_is_rebuilt_from_the_database_row(server):
    rebuilt = AnchorCard(
        id="old-card", status="ACTIVE", last4="1234", masked_pan="506099******1234"
    )
    calls = []

    def rebuild(card_id):
        calls.append(card_id)
        return (rebuilt, 2_500_00) if card_id == "old-card" else None

    fake = _process(server, rebuild)
    card = await fake.get_card("old-card")
    assert card.status == "ACTIVE" and card.available_kobo == 2_500_00
    assert await fake.get_card("never-made") is None
    # Stored once: a second process reads it from Redis, not the database.
    other = _process(server, rebuild)
    assert (await other.get_card("old-card")).available_kobo == 2_500_00
    assert calls == ["old-card", "never-made"]
    t = await other.create_card_transfer("fund", "old-card", ACCOUNT, 100, "ref-old")
    assert t.status == "COMPLETED"


def test_card_from_row_reads_our_cards_table(db_session):
    db = db_session
    user = _user(db)
    row = Card(
        user_id=user.id,
        status="frozen",
        anchor_card_id="anc-card-row-1",
        anchor_customer_id="cst-row",
        deposit_account_id="dep-row",
        product_name="NAIRA_VIRTUAL_TEST",
        last4="4321",
        masked_pan="506099******4321",
        balance_cached=Decimal("1500.50"),
    )
    db.add(row)
    db.commit()
    card, kobo = card_from_row(db, "anc-card-row-1")
    assert card.status == "INACTIVE"  # frozen stays frozen
    assert card.description == f"tb:{row.id}"
    assert card.account_id == "dep-row" and card.customer_id == "cst-row"
    assert card.last4 == "4321" and kobo == 1_500_50
    row.status = "active"
    db.commit()
    assert card_from_row(db, "anc-card-row-1")[0].status == "ACTIVE"
    row.status = "failed"
    db.commit()
    assert card_from_row(db, "anc-card-row-1") is None
    assert card_from_row(db, "unknown") is None


async def test_fake_details_for_a_live_reveal_token(server):
    a, b = _process(server), _process(server)
    card = await _card(a)
    token = (await a.create_reveal_token(card.id)).token.get_secret_value()
    details = b.fake_card_details(token)
    assert details["type"] == "CardDetails" and details["id"] == card.id
    attrs = details["attributes"]
    assert set(attrs) == {"pan", "cvv", "expiryMonth", "expiryYear"}
    assert len(attrs["pan"]) == 16 and attrs["pan"].isdigit()
    assert attrs["pan"].startswith(card.masked_pan[:6]) and attrs["pan"].endswith(card.last4)
    assert len(attrs["cvv"]) == 3 and 1 <= int(attrs["expiryMonth"]) <= 12
    assert b.fake_card_details(token) == details  # stable for the card
    assert b.fake_card_details("not-a-token") is None
    # Redis keeps only the token's hash.
    r = fakeredis.FakeRedis(server=server, decode_responses=True)
    keys = r.keys("*")
    assert any(reveal_key(token) in k for k in keys)
    assert not any(token in k for k in keys)


async def test_memory_reveal_token_expires(monkeypatch):
    from app.integrations.anchor import fake_cards_state

    fake = FakeAnchorClient()
    card = await _card(fake)
    token = (await fake.create_reveal_token(card.id)).token.get_secret_value()
    assert fake.fake_card_details(token) is not None
    now = fake_cards_state.time.monotonic()
    monkeypatch.setattr(fake_cards_state.time, "monotonic", lambda: now + 301)
    assert fake.fake_card_details(token) is None


async def test_card_service_and_funding_in_different_processes(db_session, server, monkeypatch):
    """The staging bug: the card was made by one worker and funding ran in
    another, which could not find it (500, then 503 CARD_PROVIDER_UNAVAILABLE)."""
    monkeypatch.setattr(cs, "_notify", lambda *a, **k: None)
    monkeypatch.setattr(cfs, "_notify", lambda *a, **k: None)
    db = db_session
    e = _make(db, balance="21000.00")
    web_1, web_2 = _process(server), _process(server)
    svc = CardService(db, card_client=web_1, money_client=e.fake, redis=e.redis)
    card = await svc.create(e.user)
    assert card.status == "active"
    funding = CardFundingService(db, card_client=web_2, money_client=e.fake, redis=e.redis)
    row = await funding.fund(e.user, card.id, "5000")
    assert row.status == "completed", row
    db.expire_all()
    assert db.get(Card, card.id).balance_cached == Decimal("5000.00")
    assert (await _process(server).get_card(card.anchor_card_id)).available_kobo == 5_000_00


async def test_every_hash_keeps_the_same_ttl(server):
    """A balance must not expire while its card lives on (it would read 0)."""
    a = _process(server)
    card = await _card(a)
    await a.create_card_transfer("fund", card.id, ACCOUNT, 100, "ref-ttl")
    r = fakeredis.FakeRedis(server=server, decode_responses=True)
    r.expire("anchor:fakecards:balances", 5)  # drifted
    a.add_card_payment(card.id, 10)  # any write refreshes them all
    ttls = {k: r.ttl(k) for k in r.keys("anchor:fakecards:*") if "reveal" not in k}
    assert ttls and all(t > 5 for t in ttls.values()), ttls


def test_a_creating_row_is_rebuilt_pending(db_session):
    db = db_session
    row = Card(
        user_id=_user(db).id,
        status="creating",
        anchor_card_id="anc-card-creating-1",
        anchor_customer_id="cst-row",
        deposit_account_id="dep-row",
        product_name="NAIRA_VIRTUAL_TEST",
    )
    db.add(row)
    db.commit()
    assert card_from_row(db, "anc-card-creating-1")[0].status == "PENDING"
