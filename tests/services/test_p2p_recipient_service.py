"""Recipient lookup service: reachability, display name, signed ref, throttles."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from uuid import uuid4

import pytest
from fakeredis.aioredis import FakeRedis
from jose import jwt
from redis.exceptions import RedisError

from app.core.config import settings
from app.db.models._enums import WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services.anchor_money_errors import PaymentsUnavailable
from app.services.p2p_errors import LookupLimit, RecipientExpired, RecipientNotFound
from app.services.p2p_recipient_service import P2PRecipientService, display_name

_n = count(1)


def make_user(
    db,
    *,
    provider=WalletProvider.anchor,
    status=AnchorAccountStatus.active,
    first="Ada",
    middle=None,
    last="Obi",
    account_name="ADA OBI",
    with_account=True,
    **user_kw,
):
    i = next(_n)
    user = User(
        email=f"u{i}@x.co",
        phone=f"+23480000{i:05d}",
        full_name="Signup Name",
        password_hash="x",
        **user_kw,
    )
    db.add(user)
    db.flush()
    db.add(Wallet(user_id=user.id, provider=provider, balance=Decimal("0.00")))
    if with_account:
        db.add(
            AnchorAccount(
                user_id=user.id,
                status=status,
                first_name=first,
                middle_name=middle,
                last_name=last,
                account_name=account_name,
                account_number=f"90{i:08d}",
            )
        )
    db.commit()
    db.refresh(user)
    return user


@pytest.fixture(autouse=True)
def _anchor_on(monkeypatch):
    # Recipients must pass the per-user Anchor rollout gate (phase 7).
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)


@pytest.fixture
def redis():
    return FakeRedis(decode_responses=True)


@pytest.fixture
def svc(db_session, redis):
    return P2PRecipientService(db_session, redis)


def test_resolve_by_phone_and_account_number(db_session, svc):
    caller, target = make_user(db_session), make_user(db_session)
    assert svc.resolve_by_phone(target.phone, caller.id).id == target.id
    number = target.anchor_account.account_number
    assert svc.resolve_by_account_number(number, caller.id).id == target.id


@pytest.mark.parametrize(
    "case",
    [
        "deleted",
        "inactive",
        "anonymized",
        "no_account",
        "not_active",
        "paystack",
    ],
)
def test_unreachable_cases_raise_not_found(db_session, svc, case):
    caller = make_user(db_session)
    kw = {
        "deleted": {"deleted_at": datetime.now(UTC)},
        "inactive": {"is_active": False},
        "anonymized": {"anonymized_at": datetime.now(UTC)},
        "no_account": {"with_account": False},
        "not_active": {"status": AnchorAccountStatus.account_pending},
        "paystack": {"provider": WalletProvider.paystack},
    }[case]
    target = make_user(db_session, **kw)
    with pytest.raises(RecipientNotFound):
        svc.resolve_by_phone(target.phone, caller.id)


def test_own_number_not_found(db_session, svc):
    caller = make_user(db_session)
    with pytest.raises(RecipientNotFound):
        svc.resolve_by_phone(caller.phone, caller.id)
    with pytest.raises(RecipientNotFound):
        svc.resolve_by_account_number(caller.anchor_account.account_number, caller.id)


def test_recipient_over_cap_or_spend_locked_still_found(db_session, svc):
    caller = make_user(db_session)
    target = make_user(db_session)
    w = db_session.query(Wallet).filter(Wallet.user_id == target.id).one()
    w.balance = Decimal("999999.00")
    w.spend_locked = True
    db_session.commit()
    assert svc.resolve_by_phone(target.phone, caller.id).id == target.id


def test_display_name_variants(db_session):
    one = make_user(db_session, first="Madonna", last="", middle=None, account_name=None)
    assert display_name(one) == "Madonna"
    three = make_user(db_session, first="ada", middle="chinwe", last="OBI")
    assert display_name(three) == "Ada Chinwe Obi"
    spaced = make_user(db_session, first="  ada ", middle=None, last="  obi")
    assert display_name(spaced) == "Ada Obi"
    uni = make_user(db_session, first="Ọlá", last="ÀDÉYẸMỌ")
    assert display_name(uni) == "Ọlá Àdéyẹmọ"
    apos = make_user(db_session, first="o'neil", last="ada-obi")
    assert display_name(apos) == "O'neil Ada-obi"
    fallback = make_user(db_session, first=None, last=None, account_name="ADA  OBI")
    assert display_name(fallback) == "Ada Obi"
    nothing = make_user(db_session, first=None, last=None, account_name=None)
    assert display_name(nothing) == "Timpbills user"
    no_acct = make_user(db_session, with_account=False)
    assert display_name(no_acct) == "Timpbills user"


def test_ref_is_bound_to_sender_and_expires(db_session, svc):
    sender, other, target = (make_user(db_session) for _ in range(3))
    token = svc.issue_ref(sender.id, target.id)
    assert svc.read_ref(token, sender.id) == target.id
    with pytest.raises(RecipientExpired):
        svc.read_ref(token, other.id)
    with pytest.raises(RecipientExpired):
        svc.read_ref("garbage", sender.id)
    expired = jwt.encode(
        {
            "sub": str(sender.id),
            "scope": "p2p-recipient",
            "rcp": "x",
            "exp": datetime.now(UTC) - timedelta(seconds=5),
        },
        settings.SECRET_KEY,
        algorithm="HS256",
    )
    with pytest.raises(RecipientExpired):
        svc.read_ref(expired, sender.id)
    wrong_scope = jwt.encode(
        {
            "sub": str(sender.id),
            "scope": "money-ops",
            "rcp": "x",
            "exp": datetime.now(UTC) + timedelta(minutes=5),
        },
        settings.SECRET_KEY,
        algorithm="HS256",
    )
    with pytest.raises(RecipientExpired):
        svc.read_ref(wrong_scope, sender.id)


@pytest.mark.asyncio
async def test_lookup_rate_limits_per_minute_and_day(db_session, svc, redis):
    sender, target = make_user(db_session), make_user(db_session)
    for _ in range(20):
        await svc.lookup(sender, "phone", target.phone)
    with pytest.raises(LookupLimit):
        await svc.lookup(sender, "phone", target.phone)
    # Day counter: a fresh minute but 100 already used today.
    await redis.delete(f"p2p:lookup:min:{sender.id}")
    await redis.set(f"p2p:lookup:day:{sender.id}", 100, ex=86400)
    with pytest.raises(LookupLimit):
        await svc.lookup(sender, "phone", target.phone)


@pytest.mark.asyncio
async def test_ten_misses_locks_for_an_hour_and_hit_does_not_reset(db_session, redis):
    clock = {"t": 1_000_000.0}
    svc = P2PRecipientService(db_session, redis, now=lambda: clock["t"])
    sender, target = make_user(db_session), make_user(db_session)
    for i in range(10):
        if i == 5:
            await svc.lookup(sender, "phone", target.phone)  # a hit in between
        with pytest.raises(RecipientNotFound):
            await svc.lookup(sender, "phone", "+2349000000000")
        await redis.delete(f"p2p:lookup:min:{sender.id}")
    with pytest.raises(LookupLimit):
        await svc.lookup(sender, "phone", target.phone)  # even a hit is refused
    ttl = await redis.ttl(f"p2p:lookup:lock:{sender.id}")
    assert 0 < ttl <= 3600
    await redis.delete(f"p2p:lookup:lock:{sender.id}")  # lock expiry
    assert (await svc.lookup(sender, "phone", target.phone))["name"] == "Ada Obi"


@pytest.mark.asyncio
async def test_misses_outside_rolling_hour_do_not_count(db_session, redis):
    clock = {"t": 1_000_000.0}
    svc = P2PRecipientService(db_session, redis, now=lambda: clock["t"])
    sender = make_user(db_session)
    for _ in range(9):
        with pytest.raises(RecipientNotFound):
            await svc.lookup(sender, "phone", "+2349000000000")
    clock["t"] += 3601
    await redis.delete(f"p2p:lookup:min:{sender.id}")
    with pytest.raises(RecipientNotFound):
        await svc.lookup(sender, "phone", "+2349000000000")
    assert not await redis.exists(f"p2p:lookup:lock:{sender.id}")


@pytest.mark.asyncio
async def test_redis_down_fails_closed(db_session):
    class Broken:
        def __getattr__(self, name):
            async def boom(*a, **k):
                raise RedisError("down")

            return boom

    svc = P2PRecipientService(db_session, Broken())
    sender, target = make_user(db_session), make_user(db_session)
    with pytest.raises(PaymentsUnavailable):
        await svc.lookup(sender, "phone", target.phone)


def test_unknown_uuid_is_not_found(db_session, svc):
    with pytest.raises(RecipientNotFound):
        svc.resolve_by_phone("+2348099999999", uuid4())


def test_ref_payload_does_not_expose_recipient_id(db_session, svc):
    import base64
    import json

    sender, target = make_user(db_session), make_user(db_session)
    token = svc.issue_ref(sender.id, target.id)
    seg = token.split(".")[1]
    payload = json.dumps(json.loads(base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4))))
    assert str(target.id) not in payload
    assert target.id.hex not in payload
    assert svc.read_ref(token, sender.id) == target.id


@pytest.mark.asyncio
async def test_counter_key_always_has_ttl(db_session, svc, redis):
    sender = make_user(db_session)
    await svc.check_throttles(sender.id)
    assert await redis.ttl(f"p2p:lookup:min:{sender.id}") > 0
    assert await redis.ttl(f"p2p:lookup:day:{sender.id}") > 0
