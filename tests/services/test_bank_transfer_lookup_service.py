"""Bank list cache, account resolve routing, signed beneficiary ref."""

import json
from datetime import timedelta
from uuid import uuid4

import pytest
from fakeredis.aioredis import FakeRedis
import jwt
from loguru import logger

from app.core.config import settings
from app.db.models.anchor_account import AnchorAccountStatus
from app.core.security import create_access_token
from app.integrations.anchor.errors import AnchorUnavailable
from app.integrations.anchor.fake import FakeAnchorClient
from app.services.anchor_money_errors import PaymentsUnavailable, SelfTransfer
from app.services.bank_transfer_lookup_service import BankTransferLookupService
from app.services.p2p_errors import (
    BankAccountNotFound,
    BankNotSupported,
    BeneficiaryExpired,
    LookupLimit,
)
from app.services.p2p_recipient_service import P2PRecipientService
from tests.services.test_p2p_recipient_service import make_user

ACCESS = "000014"
PROVIDUS = "000023"
NUBAN = "0123456789"


@pytest.fixture(autouse=True)
def _anchor_on(monkeypatch):
    # Phase 7: a Timpbills recipient must pass the rollout gate, which needs the
    # env flag (the transfers routes are unreachable without it anyway).
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)


@pytest.fixture
def redis():
    return FakeRedis(decode_responses=True)


@pytest.fixture
def anchor():
    return FakeAnchorClient()


@pytest.fixture
def svc(db_session, redis, anchor):
    return BankTransferLookupService(db_session, anchor, redis)


async def test_banks_cached_24h_and_served_stale_on_outage(svc, anchor, redis):
    first = await svc.banks()
    assert first == sorted(first, key=lambda b: b["name"])
    assert {"code": PROVIDUS, "name": "PROVIDUS BANK"} in first
    assert 0 < await redis.ttl("anchor:banks:v1") <= 86400
    # cache hit: Anchor is not asked again
    anchor.fail_next(503)
    assert await svc.banks() == first
    anchor._fail_next = None
    # cache expired, Anchor down: the stale copy is served
    await redis.delete("anchor:banks:v1")
    anchor.fail_next(503)
    assert await svc.banks() == first


async def test_banks_no_cache_and_anchor_down_is_payments_unavailable(svc, anchor):
    anchor.fail_next(503)
    with pytest.raises(PaymentsUnavailable):
        await svc.banks()


async def test_resolve_providus_timpbills_account_routes_book_with_recipient_ref(
    svc, db_session, redis
):
    me = make_user(db_session)
    target = make_user(db_session, first="ada", last="obi")
    out = await svc.resolve(me, PROVIDUS, target.anchor_account.account_number)
    assert out["route"] == "timpbills"
    assert out["name"] == "Ada Obi"
    rid = P2PRecipientService(db_session, redis).read_ref(out["recipient_ref"], me.id)
    assert rid == target.id
    assert "beneficiary_ref" not in out


async def test_resolve_providus_number_not_ours_goes_to_name_enquiry(svc, db_session, anchor):
    me = make_user(db_session)
    anchor.set_account_name(PROVIDUS, NUBAN, "OTHER PERSON")
    out = await svc.resolve(me, PROVIDUS, NUBAN)
    assert out["route"] == "bank"
    assert out["account_name"] == "OTHER PERSON"


async def test_resolve_other_bank_returns_beneficiary_ref_and_name(svc, db_session, anchor):
    me = make_user(db_session)
    anchor.set_account_name(ACCESS, NUBAN, "TEST PERSON")
    out = await svc.resolve(me, ACCESS, NUBAN)
    assert out["route"] == "bank"
    assert out["account_name"] == "TEST PERSON"
    assert out["bank_name"] == "ACCESS BANK"
    ref = svc.read_beneficiary_ref(out["beneficiary_ref"], me.id)
    assert ref.bank_code == ACCESS and ref.account_number == NUBAN
    assert ref.account_name == "TEST PERSON" and ref.bank_name == "ACCESS BANK"


async def test_resolve_own_account_number_422_self(svc, db_session):
    me = make_user(db_session)
    with pytest.raises(SelfTransfer):
        await svc.resolve(me, PROVIDUS, me.anchor_account.account_number)


async def test_resolve_unknown_bank_code_422(svc, db_session):
    me = make_user(db_session)
    with pytest.raises(BankNotSupported):
        await svc.resolve(me, "999998", NUBAN)


async def test_resolve_non_digit_account_number_rejected(svc, db_session):
    me = make_user(db_session)
    for bad in ("12345", "12345abcde", "١٢٣٤٥٦٧٨٩٠"):
        with pytest.raises(BankAccountNotFound):
            await svc.resolve(me, ACCESS, bad)


async def test_resolve_name_enquiry_miss_404(svc, db_session, anchor):
    me = make_user(db_session)
    anchor.miss_account(ACCESS, NUBAN)
    with pytest.raises(BankAccountNotFound):
        await svc.resolve(me, ACCESS, NUBAN)


async def test_resolve_anchor_outage_is_payments_unavailable(svc, db_session, anchor):
    me = make_user(db_session)
    await svc.banks()  # warm the cache so only the enquiry hits the outage
    anchor.fail_next(503)
    with pytest.raises(PaymentsUnavailable):
        await svc.resolve(me, ACCESS, NUBAN)


async def test_resolve_shares_p2p_lookup_throttles(svc, db_session, redis):
    me = make_user(db_session)
    p2p = P2PRecipientService(db_session, redis)
    for _ in range(20):  # the phase 5 lookup uses up the minute counter
        await p2p.check_throttles(me.id)
    with pytest.raises(LookupLimit):
        await svc.resolve(me, ACCESS, NUBAN)
    # and the reverse: bank resolves consume the same counters
    other = make_user(db_session)
    for _ in range(20):
        await svc.resolve(other, ACCESS, NUBAN)
    with pytest.raises(LookupLimit):
        await p2p.check_throttles(other.id)


def test_beneficiary_ref_bound_to_sender_and_expires(svc, db_session):
    me = make_user(db_session)
    stranger = uuid4()
    token = svc.issue_beneficiary_ref(me.id, ACCESS, NUBAN, "TEST PERSON", "ACCESS BANK")
    claims = jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"])
    assert claims["scope"] == "bank-beneficiary" and claims["sub"] == str(me.id)
    # the account number and name never ride in clear
    assert NUBAN not in token and "TEST PERSON" not in json.dumps(claims)
    assert svc.read_beneficiary_ref(token, me.id).account_number == NUBAN
    with pytest.raises(BeneficiaryExpired):
        svc.read_beneficiary_ref(token, stranger)
    with pytest.raises(BeneficiaryExpired):
        svc.read_beneficiary_ref("garbage", me.id)
    wrong_scope = create_access_token(
        subject=str(me.id), extra={"scope": "p2p-recipient"}, expires_in=timedelta(minutes=5)
    )
    with pytest.raises(BeneficiaryExpired):
        svc.read_beneficiary_ref(wrong_scope, me.id)
    expired = create_access_token(
        subject=str(me.id),
        extra={"scope": "bank-beneficiary", "ben": "x"},
        expires_in=timedelta(seconds=-5),
    )
    with pytest.raises(BeneficiaryExpired):
        svc.read_beneficiary_ref(expired, me.id)


async def test_resolve_never_logs_account_number_or_name(svc, db_session, anchor):
    me = make_user(db_session)
    anchor.set_account_name(ACCESS, NUBAN, "SECRET PERSON NAME")
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    try:
        await svc.resolve(me, ACCESS, NUBAN)
        anchor.miss_account(ACCESS, "9876543210")
        with pytest.raises(BankAccountNotFound):
            await svc.resolve(me, ACCESS, "9876543210")
    finally:
        logger.remove(sink)
    text = "\n".join(lines)
    assert "outcome=" in text and "route=bank" in text
    for secret in (NUBAN, "9876543210", "SECRET PERSON NAME", "TEST PERSON"):
        assert secret not in text


async def test_banks_unreachable_anchor_error_type(svc, anchor):
    anchor.fail_next(503)
    with pytest.raises(PaymentsUnavailable):
        await svc.banks()
    assert issubclass(AnchorUnavailable, Exception)


# ── own bank code from settings (ANCHOR_OWN_BANK_CODE), not a Providus constant ──
# These pretend our accounts live at ACCESS ("000014", in the fake bank list) so
# the configured code is visibly different from Providus.


async def test_resolve_uses_the_configured_own_bank_code(svc, db_session, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", ACCESS)
    me = make_user(db_session)
    target = make_user(db_session, first="ada", last="obi")
    out = await svc.resolve(me, ACCESS, target.anchor_account.account_number)
    assert out["route"] == "timpbills" and out["recipient_ref"]
    with pytest.raises(SelfTransfer):
        await svc.resolve(me, ACCESS, me.anchor_account.account_number)


async def test_providus_is_not_special_when_our_bank_is_another(
    svc, db_session, anchor, monkeypatch
):
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", ACCESS)
    me = make_user(db_session)
    target = make_user(db_session)  # row has no stored bank_code: it is at the configured bank
    number = target.anchor_account.account_number
    anchor.set_account_name(PROVIDUS, number, "SOMEONE AT PROVIDUS")
    out = await svc.resolve(me, PROVIDUS, number)
    assert out["route"] == "bank" and out["account_name"] == "SOMEONE AT PROVIDUS"


async def test_a_code_stored_on_our_row_still_routes_free_after_the_setting_drifts(
    svc, db_session, monkeypatch
):
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", ACCESS)
    me = make_user(db_session)
    target = make_user(db_session, first="ada", last="obi")
    target.anchor_account.bank_code = PROVIDUS  # issued at Providus (sandbox era)
    me.anchor_account.bank_code = PROVIDUS
    db_session.commit()
    out = await svc.resolve(me, PROVIDUS, target.anchor_account.account_number)
    assert out["route"] == "timpbills"
    with pytest.raises(SelfTransfer):
        await svc.resolve(me, PROVIDUS, me.anchor_account.account_number)


async def test_setting_match_ignores_a_row_issued_at_another_bank(
    svc, db_session, anchor, monkeypatch
):
    # The setting says Providus, but this row's stored code says 9PSB: the same ten
    # digits typed under Providus are someone else's account and go over NIP.
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", PROVIDUS)
    me = make_user(db_session)
    target = make_user(db_session)
    target.anchor_account.bank_code = "120001"
    db_session.commit()
    number = target.anchor_account.account_number
    anchor.set_account_name(PROVIDUS, number, "PROVIDUS OWNER")
    out = await svc.resolve(me, PROVIDUS, number)
    assert out["route"] == "bank" and out["account_name"] == "PROVIDUS OWNER"


@pytest.mark.parametrize("status", ["frozen", "number_pending"])
async def test_unreachable_timpbills_account_is_not_found_never_a_name_enquiry(
    svc, db_session, anchor, status
):
    me = make_user(db_session)
    target = make_user(db_session, status=AnchorAccountStatus(status))
    number = target.anchor_account.account_number
    anchor.set_account_name(PROVIDUS, number, "WOULD BE NIP")
    with pytest.raises(BankAccountNotFound):
        await svc.resolve(me, PROVIDUS, number)
