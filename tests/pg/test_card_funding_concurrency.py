"""Postgres only: adding money to a card and a P2P send racing (virtual cards
plan Task C4, Review Focus 2).

Both take the per user money lock (shared Redis, as in production): one goes
in, the other is refused as busy or finds the money already promised, so the
two can never together spend more than the balance.
"""

from decimal import Decimal

import pytest
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis

from app.db.models.app_setting import AppSetting
from app.db.models.card import Card, CardTransfer
from app.services.anchor_money_service import AnchorMoneyService, P2POutcome
from app.services.card_errors import CardBusy, CardInsufficientBalance
from app.services.card_funding_service import CardFundingService
from tests.pg.test_concurrency_money import DEP_A, DEP_B, check, count, mirror, mk_user, seed_anchor

pytestmark = pytest.mark.pg


def _seed(pg, fake):
    s = pg.factory()
    a = mk_user(s, DEP_A, "5500000001", "6000.00")
    b = mk_user(s, DEP_B, "5500000002", "100.00", first="Bola", last="Ade")
    s.add(AppSetting(key="cards_enabled", value="true"))
    seed_anchor(fake, dep_acct_a=600_000, dep_acct_b=10_000)
    fake._card_seq += 1
    anchor_card_id = f"fake-card-{fake._card_seq}"
    from app.integrations.anchor.schemas import AnchorCard

    fake._cards[anchor_card_id] = AnchorCard(
        id=anchor_card_id,
        status="ACTIVE",
        currency="NGN",
        last4="4001",
        masked_pan="506099******4001",
        customer_id="cst-a",
        account_id=DEP_A,
    )
    fake._card_balances[anchor_card_id] = 0
    card = Card(
        user_id=a,
        status="active",
        anchor_card_id=anchor_card_id,
        anchor_customer_id="cst-a",
        deposit_account_id=DEP_A,
        product_name="NAIRA_VIRTUAL_TEST",
        currency="NGN",
        last4="4001",
    )
    s.add(card)
    s.commit()
    card_id = card.id
    s.close()
    return a, b, card_id


def test_concurrent_fund_and_p2p_cannot_overspend(pg, fake_anchor, race, monkeypatch):
    from app.services import card_funding_service as cfs

    monkeypatch.setattr(cfs, "_notify", lambda *a, **k: None)
    a, b, card_id = _seed(pg, fake_anchor)
    server = FakeServer()

    async def fund(r):
        from app.db.models.user import User

        redis = FakeRedis(server=server, decode_responses=True)
        svc = CardFundingService(
            r.session, card_client=fake_anchor, money_client=fake_anchor, redis=redis
        )
        user = r.session.get(User, a)
        r.sync()
        return await svc.fund(user, card_id, "5000")

    async def send(r):
        redis = FakeRedis(server=server, decode_responses=True)
        svc = AnchorMoneyService(r.session, fake_anchor, redis)
        r.sync()
        return await svc.send_p2p(
            sender_id=a,
            recipient_id=b,
            amount=Decimal("3000.00"),
            narration=None,
            idem_key="pg-card-race",
        )

    f, p = race(fund, send)
    funded = f.error is None and f.value.status == "completed"
    sent = p.error is None and p.value.outcome is P2POutcome.completed
    assert not (funded and sent), (f.value, f.error, p.value, p.error)
    assert funded or sent
    if not funded:
        assert isinstance(f.error, (CardBusy, CardInsufficientBalance)), f.error
    if not sent:
        assert p.error is not None or p.value.outcome is not P2POutcome.completed
        if p.error is not None:
            assert type(p.error).__name__ in ("PurchaseInFlight", "InsufficientBalance"), p.error
    c = check(pg)
    balance = mirror(c, a)
    assert balance == Decimal("1000.00" if funded else "3000.00")
    # The mirror equals Anchor: nothing moved that the mirror does not show.
    assert fake_anchor._balances[DEP_A] == int(balance * 100)
    assert count(c, CardTransfer, CardTransfer.status == "completed") == (1 if funded else 0)
    c.close()
