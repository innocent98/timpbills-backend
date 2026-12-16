"""Showing the card details (virtual cards plan Task C7, Review Focus 5)."""

import logging
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from loguru import logger

from app.core.config import settings
from app.db.base import Base
from app.db.models._enums import UserAccessState
from app.db.models.app_setting import AppSetting
from app.db.models.card import Card
from app.integrations.anchor.cards import AnchorCardClient
from app.services.card_errors import (
    CardNotActive,
    CardNotFound,
    CardProviderUnavailable,
    CardRevealLimit,
    CardRevealStalePin,
    CardsDisabled,
    CardUnavailable,
)
from app.services.card_reveal_service import CardRevealService, pin_claims_fresh
from tests.services.test_card_funding import _env_with_card
from tests.services.test_card_service import _env  # noqa: F401
from tests.services.test_card_service import _user


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    from app.services import card_service as cs

    monkeypatch.setattr(cs, "_notify", lambda *a, **k: None)


def _claims(age_s: float = 1.0) -> dict:
    issued = datetime.now(UTC) - timedelta(seconds=age_s)
    return {
        "sub": "x",
        "scope": "money-ops",
        "jti": uuid.uuid4().hex,
        "iat": int(issued.timestamp()),
        "iat_ms": int(issued.timestamp() * 1000),
    }


async def _setup(db):
    e = await _env_with_card(db)
    e.reveal = CardRevealService(db, card_client=e.fake, redis=e.redis)
    return e


async def test_reveal_requires_fresh_pin_or_biometric(db_session):
    db = db_session
    e = await _setup(db)
    with pytest.raises(CardRevealStalePin):
        await e.reveal.reveal(e.user, e.card_id, _claims(age_s=90))
    claims = _claims()
    out = await e.reveal.reveal(e.user, e.card_id, claims)
    assert out["reveal_token"] and out["expires_in_seconds"] == 300 and out["expires_at"]
    # One PIN entry opens the details once: the 5 minute payment window is no
    # window to read the card.
    with pytest.raises(CardRevealStalePin):
        await e.reveal.reveal(e.user, e.card_id, claims)
    assert e.fake.reveal_tokens_issued == 1
    assert not pin_claims_fresh({"jti": "x"})  # no iat: never fresh


async def test_reveal_only_own_active_card(db_session):
    db = db_session
    e = await _setup(db)
    other = _user(db)
    with pytest.raises(CardNotFound):
        await e.reveal.reveal(other, e.card_id, _claims())
    with pytest.raises(CardNotFound):
        await e.reveal.reveal(e.user, uuid.uuid4(), _claims())
    for status in ("creating", "terminating", "terminated", "failed"):
        db.query(Card).filter(Card.id == e.card_id).update({"status": status})
        db.commit()
        with pytest.raises(CardNotActive):
            await e.reveal.reveal(e.user, e.card_id, _claims())
    assert e.fake.reveal_tokens_issued == 0


async def test_frozen_card_cannot_reveal(db_session):
    db = db_session
    e = await _setup(db)
    db.query(Card).filter(Card.id == e.card_id).update(
        {"status": "frozen", "user_frozen_at": datetime.now(UTC)}
    )
    db.commit()
    with pytest.raises(CardNotActive):
        await e.reveal.reveal(e.user, e.card_id, _claims())
    db.query(Card).filter(Card.id == e.card_id).update(
        {"status": "compliance_frozen", "compliance_frozen_at": datetime.now(UTC)}
    )
    db.commit()
    with pytest.raises(CardUnavailable):
        await e.reveal.reveal(e.user, e.card_id, _claims())
    # Limited a moment ago, card not yet frozen by the converge: still no.
    db.query(Card).filter(Card.id == e.card_id).update(
        {"status": "active", "user_frozen_at": None, "compliance_frozen_at": None}
    )
    e.user.access_state = UserAccessState.restricted
    db.commit()
    with pytest.raises(CardUnavailable):
        await e.reveal.reveal(e.user, e.card_id, _claims())
    assert e.fake.reveal_tokens_issued == 0


async def test_reveal_flag_off_and_anchor_down(db_session):
    db = db_session
    e = await _setup(db)
    e.fake.card_fail_next(503)
    with pytest.raises(CardProviderUnavailable):
        await e.reveal.reveal(e.user, e.card_id, _claims())
    db.query(AppSetting).filter(AppSetting.key == "cards_enabled").update({"value": "false"})
    db.commit()
    with pytest.raises(CardsDisabled):
        await e.reveal.reveal(e.user, e.card_id, _claims())


async def test_reveal_rate_limited(db_session):
    db = db_session
    e = await _setup(db)
    for _ in range(5):
        await e.reveal.reveal(e.user, e.card_id, _claims())
    claims = _claims()
    with pytest.raises(CardRevealLimit):
        await e.reveal.reveal(e.user, e.card_id, claims)
    assert e.fake.reveal_tokens_issued == 5
    # Refused over the limit: that PIN token was not spent on it.
    assert len(await e.redis.keys("card_reveal_pin:*")) == 5


async def test_reveal_token_not_stored_or_logged(db_session, caplog):
    db = db_session
    e = await _setup(db)
    seen: list[str] = []
    sink = logger.add(lambda m: seen.append(str(m)), level="DEBUG")
    caplog.set_level(logging.DEBUG)
    try:
        out = await e.reveal.reveal(e.user, e.card_id, _claims())
    finally:
        logger.remove(sink)
    token = out["reveal_token"]
    assert token not in caplog.text and not any(token in m for m in seen)
    assert any("card_reveal_issued" in m for m in seen)
    # Not in any table, not in Redis.
    db.expire_all()
    for table in Base.metadata.sorted_tables:
        for row in db.execute(table.select()).all():
            assert token not in str(row), table.name
    for key in await e.redis.keys("*"):
        assert token not in key
        if await e.redis.type(key) == "string":
            assert token not in (await e.redis.get(key) or "")


async def test_details_url_from_settings(db_session, monkeypatch):
    db = db_session
    e = await _setup(db)
    monkeypatch.setattr(settings, "ANCHOR_CARDS_BASE_URL", "https://apiv2.anchor.test")
    monkeypatch.setattr(
        e.fake, "card_details_url", lambda: AnchorCardClient.card_details_url(e.fake)
    )
    out = await e.reveal.reveal(e.user, e.card_id, _claims())
    assert out["details_url"] == "https://apiv2.anchor.test/api/v1/cards/details"


# ── Opus review findings (C7) ───────────────────────────────────────────


async def test_reveal_window_always_has_a_ttl(db_session):
    db = db_session
    e = await _setup(db)
    await e.reveal.reveal(e.user, e.card_id, _claims())
    key = f"card_reveal_count:{e.user.id}"
    assert 0 < await e.redis.ttl(key) <= 3600


async def test_failed_attempts_do_not_use_the_quota(db_session):
    db = db_session
    e = await _setup(db)
    key = f"card_reveal_count:{e.user.id}"
    claims = _claims()
    await e.reveal.reveal(e.user, e.card_id, claims)
    for _ in range(3):  # replays of a spent PIN token
        with pytest.raises(CardRevealStalePin):
            await e.reveal.reveal(e.user, e.card_id, claims)
    assert int(await e.redis.get(key)) == 1
    # Anchor down: the slot and the PIN token come back.
    again = _claims()
    e.fake.card_fail_next(503)
    with pytest.raises(CardProviderUnavailable):
        await e.reveal.reveal(e.user, e.card_id, again)
    assert int(await e.redis.get(key)) == 1
    assert (await e.reveal.reveal(e.user, e.card_id, again))["reveal_token"]


async def test_freeze_during_the_anchor_call_drops_the_token(db_session):
    db = db_session
    e = await _setup(db)
    real = e.fake.create_reveal_token

    async def frozen_meanwhile(cid):
        token = await real(cid)
        db.query(Card).filter(Card.id == e.card_id).update(
            {"status": "frozen", "user_frozen_at": datetime.now(UTC)}
        )
        db.commit()
        return token

    e.fake.create_reveal_token = frozen_meanwhile
    with pytest.raises(CardNotActive):
        await e.reveal.reveal(e.user, e.card_id, _claims())
    assert e.fake.reveal_tokens_issued == 1  # minted at Anchor, never handed out
