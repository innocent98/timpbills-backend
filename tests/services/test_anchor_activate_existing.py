"""L5: a tier 2/3 user with no stored BVN opens an Anchor account by retyping
the BVN. The last 2 digits must match the passed BVN record; the BVN never
appears in a log line."""

import base64
import logging
from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.pii_access import read_bvn
from app.core.pii_crypto import blind_index, encrypt_pii
from app.db.models.anchor_account import AnchorAccount
from app.db.models.anchor_account import AnchorAccountStatus as S
from app.db.models.kyc_record import KycRecord
from app.db.models.user import KycLevel, User
from app.schemas.anchor_account import AddressIn
from app.services.anchor_account_service import (
    ActivationAlreadyDone,
    ActivationBvnInUse,
    ActivationBvnMismatch,
    ActivationProfileIncomplete,
    ActivationTierTooLow,
    AnchorAccountService,
)

BVN = "22222222211"
SAME_TAIL = "33333333311"
OTHER_TAIL = "22222222299"
ADDR = AddressIn(line1="12 Marina Road", city="Ikeja", state="Lagos")


@pytest.fixture(autouse=True)
def _pii(monkeypatch):
    monkeypatch.setattr(
        settings, "PII_ENCRYPTION_KEYS", "k1:" + base64.b64encode(b"\x01" * 32).decode()
    )
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k1")
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", "b" * 40)


class _Errors:
    text = ""


@pytest.fixture
def caplog_errors():
    from loguru import logger

    cap = _Errors()
    hid = logger.add(lambda m: setattr(cap, "text", cap.text + str(m)), level="ERROR")
    yield cap
    logger.remove(hid)


def _user(db, kyc=KycLevel.tier_2, dob=date(1990, 1, 1), gender="female") -> User:
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**9:09d}",
        full_name="Ada Obi",
        password_hash="x",
        kyc_level=kyc,
        email_verified=True,
        date_of_birth=dob,
        gender=gender,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _passed(db, user, masked="•••••••••11", status="success") -> KycRecord:
    rec = KycRecord(
        user_id=user.id,
        verification_type="bvn",
        provider="dojah",
        provider_reference=f"KYC-BVN-{uuid4().hex[:12]}",
        status=status,
        tier_before=1,
        masked_id=masked,
    )
    db.add(rec)
    db.commit()
    return rec


def _svc(db) -> AnchorAccountService:
    return AnchorAccountService(db, None)


def test_tier2_with_matching_last_two_and_dob_enqueues_account(db_session):
    u = _user(db_session)
    _passed(db_session, u)
    row = _svc(db_session).activate_existing(u, BVN, "female", ADDR)
    db_session.refresh(u)
    assert u.bvn_bidx == blind_index(BVN)
    assert read_bvn(u, purpose="test") == BVN
    assert row.status == S.awaiting_bvn
    assert (row.address_line1, row.city, row.state) == ("12 Marina Road", "Ikeja", "Lagos")
    assert row.gender == "Female"


def test_tier3_is_accepted(db_session):
    u = _user(db_session, kyc=KycLevel.tier_3)
    _passed(db_session, u)
    _svc(db_session).activate_existing(u, BVN, "female", ADDR)
    assert u.bvn_bidx == blind_index(BVN)


def test_tier1_rejected_uses_normal_bvn_step(db_session):
    u = _user(db_session, kyc=KycLevel.tier_1)
    with pytest.raises(ActivationTierTooLow):
        _svc(db_session).activate_existing(u, BVN, "female", ADDR)
    assert u.bvn_bidx is None


def test_mismatch_last_two_422(db_session):
    u = _user(db_session)
    _passed(db_session, u, masked="•••••••••11")
    with pytest.raises(ActivationBvnMismatch):
        _svc(db_session).activate_existing(u, OTHER_TAIL, "female", ADDR)
    assert u.bvn_bidx is None and u.bvn_ciphertext is None


def test_no_passed_bvn_record_422(db_session):
    u = _user(db_session)
    _passed(db_session, u, status="failed")
    with pytest.raises(ActivationBvnMismatch):
        _svc(db_session).activate_existing(u, BVN, "female", ADDR)


def test_latest_passed_record_wins(db_session):
    u = _user(db_session)
    _passed(db_session, u, masked="•••••••••99")
    _passed(db_session, u, masked="•••••••••11")
    _svc(db_session).activate_existing(u, BVN, "female", ADDR)
    assert u.bvn_bidx == blind_index(BVN)


def test_bvn_in_use_409(db_session):
    other = _user(db_session)
    other.bvn_bidx = blind_index(BVN)
    other.bvn_ciphertext = encrypt_pii(BVN)
    db_session.commit()
    u = _user(db_session)
    _passed(db_session, u)
    with pytest.raises(ActivationBvnInUse):
        _svc(db_session).activate_existing(u, BVN, "female", ADDR)
    assert u.bvn_bidx is None


def test_already_has_bvn_409(db_session):
    u = _user(db_session)
    _passed(db_session, u)
    u.bvn_bidx = blind_index(BVN)
    u.bvn_ciphertext = encrypt_pii(BVN)
    db_session.commit()
    with pytest.raises(ActivationAlreadyDone):
        _svc(db_session).activate_existing(u, SAME_TAIL, "female", ADDR)


def test_same_bvn_retry_returns_the_row(db_session):
    u = _user(db_session)
    _passed(db_session, u)
    first = _svc(db_session).activate_existing(u, BVN, "female", ADDR)
    again = _svc(db_session).activate_existing(u, BVN, "female", ADDR)
    assert again.id == first.id


def test_missing_dob_is_profile_incomplete(db_session):
    u = _user(db_session, dob=None)
    _passed(db_session, u)
    with pytest.raises(ActivationProfileIncomplete) as ei:
        _svc(db_session).activate_existing(u, BVN, "female", ADDR)
    assert ei.value.fields == ["date_of_birth"]


def test_gender_address_collected_when_missing(db_session):
    u = _user(db_session, gender=None)
    _passed(db_session, u)
    with pytest.raises(ActivationProfileIncomplete) as ei:
        _svc(db_session).activate_existing(u, BVN, None, None)
    assert ei.value.fields == ["gender", "address"]
    db_session.refresh(u)
    assert u.bvn_bidx is None  # nothing stored while the profile is incomplete

    row = _svc(db_session).activate_existing(u, BVN, "male", ADDR)
    assert u.gender == "male" and row.gender == "Male"
    assert row.city == "Ikeja"


def test_known_gender_and_address_not_required(db_session):
    u = _user(db_session)
    _passed(db_session, u)
    _svc(db_session).ensure_row(u, address=ADDR, gender="female")
    row = _svc(db_session).activate_existing(u, BVN, None, None)
    assert row.address_line1 == "12 Marina Road"


def test_existing_row_is_reused_not_duplicated(db_session):
    u = _user(db_session)
    _passed(db_session, u)
    _svc(db_session).ensure_row(u, address=ADDR, gender="female")
    _svc(db_session).activate_existing(u, BVN, "female", ADDR)
    rows = db_session.execute(select(AnchorAccount).where(AnchorAccount.user_id == u.id)).all()
    assert len(rows) == 1


def test_never_logs_bvn(db_session, caplog):
    u = _user(db_session)
    _passed(db_session, u)
    with caplog.at_level(logging.DEBUG):
        _svc(db_session).activate_existing(u, BVN, "female", ADDR)
        _svc(db_session).activate_existing(u, BVN, "female", ADDR)
        with pytest.raises(ActivationAlreadyDone):
            _svc(db_session).activate_existing(u, OTHER_TAIL, "female", ADDR)
    assert BVN not in caplog.text


def test_rejection_then_reactivation_with_the_right_bvn_reuses_the_row(db_session):
    import asyncio

    from app.integrations.anchor.fake import FakeAnchorClient

    fake = FakeAnchorClient()
    svc = AnchorAccountService(db_session, fake)
    u = _user(db_session)
    _passed(db_session, u)
    wrong = "99999999911"  # same last two digits, wrong BVN
    row = svc.activate_existing(u, wrong, "female", ADDR)
    assert row.bvn_source == "l5"
    fake.set_kyc_outcome("rejected_other")
    row = asyncio.run(svc.advance(u.id))
    assert row.status == S.kyc_rejected
    customer_id = row.customer_id
    db_session.refresh(u)
    assert u.bvn_bidx is None and u.bvn_ciphertext is None

    fake.set_kyc_outcome("approved")
    row = svc.activate_existing(u, BVN, None, None)
    assert row.status == S.awaiting_bvn
    assert row.customer_id == customer_id
    assert row.rejection_reason is None and row.attempts == 0
    db_session.refresh(u)
    assert u.bvn_bidx == blind_index(BVN)
    rows = db_session.execute(select(AnchorAccount).where(AnchorAccount.user_id == u.id)).all()
    assert len(rows) == 1
    row = asyncio.run(svc.advance(u.id))
    assert row.status == S.active


def test_same_bvn_retry_after_phone_refusal_is_needs_support(db_session):
    from app.services.anchor_account_service import ActivationNeedsSupport

    u = _user(db_session)
    _passed(db_session, u)
    row = _svc(db_session).activate_existing(u, BVN, "female", ADDR)
    row.status = S.kyc_rejected
    row.rejection_reason = "phone_update_refused"
    db_session.commit()
    # u.bvn_bidx is still set here (a row from before the release): the guard
    # must fire BEFORE the "retry of a lost response" branch, not loop on 200.
    with pytest.raises(ActivationNeedsSupport):
        _svc(db_session).activate_existing(u, BVN, None, None)
    db_session.refresh(row)
    assert row.status == S.kyc_rejected and row.rejection_reason == "phone_update_refused"


def _reject_cycle(db_session, svc, fake, u, bvn, outcome="rejected_other"):
    import asyncio

    fake.set_kyc_outcome(outcome)
    svc.activate_existing(u, bvn, "female", ADDR)
    row = asyncio.run(svc.advance(u.id))
    assert row.status == S.kyc_rejected
    return row


def test_l5_identity_rejection_always_releases_bvn_cap_then_needs_support(
    db_session, caplog_errors
):
    from app.integrations.anchor.fake import FakeAnchorClient
    from app.services.anchor_account_service import ActivationNeedsSupport

    fake = FakeAnchorClient()
    svc = AnchorAccountService(db_session, fake)
    u = _user(db_session)
    _passed(db_session, u)
    wrong = "99999999911"
    for n in (1, 2):
        row = _reject_cycle(db_session, svc, fake, u, wrong)
        assert row.l5_reentries == n
        db_session.refresh(u)
        assert u.bvn_bidx is None
    assert "anchor_l5_rejected_needs_ops" not in caplog_errors.text
    # third rejection: the BVN is STILL released, the row is terminal, ops alerted
    row = _reject_cycle(db_session, svc, fake, u, wrong)
    assert row.l5_reentries == 3 and row.status == S.kyc_rejected
    db_session.refresh(u)
    assert u.bvn_bidx is None and u.bvn_ciphertext is None
    assert "anchor_l5_rejected_needs_ops" in caplog_errors.text
    with pytest.raises(ActivationNeedsSupport):
        svc.activate_existing(u, wrong, "female", ADDR)
    db_session.refresh(u)
    assert u.bvn_bidx is None  # nothing stored by the refused attempt
    rows = db_session.execute(select(AnchorAccount).where(AnchorAccount.user_id == u.id)).all()
    assert len(rows) == 1


def test_l5_reentry_does_not_reset_attempts(db_session):
    from app.integrations.anchor.fake import FakeAnchorClient

    fake = FakeAnchorClient()
    svc = AnchorAccountService(db_session, fake)
    u = _user(db_session)
    _passed(db_session, u)
    row = _reject_cycle(db_session, svc, fake, u, "99999999911")
    row.attempts = 3
    db_session.commit()
    row = svc.activate_existing(u, BVN, None, None)
    assert row.status == S.awaiting_bvn and row.attempts == 3


def test_l5_non_identity_rejection_releases_bvn_and_is_terminal(db_session, caplog_errors):
    from app.integrations.anchor.fake import FakeAnchorClient
    from app.services.anchor_account_service import ActivationNeedsSupport

    fake = FakeAnchorClient()
    svc = AnchorAccountService(db_session, fake)
    u = _user(db_session)
    _passed(db_session, u)
    row = _reject_cycle(db_session, svc, fake, u, "99999999911", outcome="rejected_policy")
    assert row.l5_reentries == 0
    db_session.refresh(u)
    assert u.bvn_bidx is None and u.bvn_ciphertext is None  # released, never squatted
    assert "anchor_l5_rejected_needs_ops" in caplog_errors.text
    with pytest.raises(ActivationNeedsSupport):
        svc.activate_existing(u, "99999999911", "female", ADDR)
    db_session.refresh(u)
    assert u.bvn_bidx is None


def test_l5_phone_refusal_releases_bvn(db_session):
    import asyncio

    from app.integrations.anchor.fake import FakeAnchorClient

    fake = FakeAnchorClient()
    svc = AnchorAccountService(db_session, fake)
    u = _user(db_session)
    _passed(db_session, u)
    row = svc.activate_existing(u, BVN, "female", ADDR)
    asyncio.run(svc.advance(u.id))
    row = db_session.execute(select(AnchorAccount).where(AnchorAccount.user_id == u.id)).scalar_one()
    row.status = S.phone_reverify
    db_session.commit()
    # release path used by the phone-refused branch
    row.status = S.kyc_rejected
    row.rejection_reason = "phone_update_refused"
    assert svc._release_l5_bvn(row, reason="phone_update_refused") is True
    db_session.commit()
    db_session.refresh(u)
    assert u.bvn_bidx is None and u.bvn_ciphertext is None
