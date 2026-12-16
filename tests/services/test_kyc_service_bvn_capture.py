"""BVN/NIN capture at KYC: encrypted at rest, cross-checked with Dojah, and the
Anchor account opened on a BVN pass."""

import base64
from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.pii_access import read_bvn
from app.core.pii_crypto import blind_index, decrypt_pii, encrypt_pii
from app.db.models.anchor_account import AnchorAccount
from app.db.models.kyc_record import KycRecord
from app.db.models.user import KycLevel, User
from app.integrations.dojah.schemas import KycVerificationResult
from app.schemas.anchor_account import AddressIn
from app.services.kyc_service import KycService, ProfileIncomplete

BVN = "22222222211"
OTHER_BVN = "22222222233"
NIN = "33333333344"
ADDR = AddressIn(line1="12 Marina Road", city="Ikeja", state="Lagos")


@pytest.fixture(autouse=True)
def _pii(monkeypatch):
    monkeypatch.setattr(
        settings, "PII_ENCRYPTION_KEYS", "k1:" + base64.b64encode(b"\x01" * 32).decode()
    )
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k1")
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", "b" * 40)


@pytest.fixture
def enqueued(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(
        "app.workers.tasks.anchor_tasks.open_anchor_account.delay",
        lambda *a, **kw: calls.append((a, kw)),
    )
    monkeypatch.setattr("app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: None)
    return calls


def _user(db, kyc=KycLevel.tier_1, dob=date(1990, 1, 1), gender="female") -> User:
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


def _result(vt="bvn", *, id_number=None, masked=None, **kw) -> KycVerificationResult:
    base: dict = {
        "verification_type": vt,
        "status": "success",
        "id_verified": True,
        "liveness_passed": True,
        "face_match": True,
        "face_match_confidence": 100,
        "masked_id": masked or "•" * 9 + "11",
        "provider_reference": "x",
        "id_number": id_number,
        "identity_phone": "08012345678",
        "identity_gender": "Female",
        "identity_first_name": "Ada",
        "identity_last_name": "Obi",
        "identity_middle_name": "Grace",
    }
    base.update(kw)
    return KycVerificationResult(**base)


def _provider(monkeypatch, result):
    class _P:
        async def fetch_verification(self, *, reference_id):
            return result

    monkeypatch.setattr("app.services.kyc_service.get_kyc_provider", lambda: _P())


def _start(db, user, vt="bvn", id_number=BVN, **kw):
    return KycService(db=db).start_verification(
        user=user, verification_type=vt, id_number=id_number, **kw
    )


@pytest.fixture
def flag_on(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)


def _all_text(db, user) -> str:
    """Every column of user, kyc_records and anchor_accounts as one string."""
    out = []
    for model, col in (
        (User, User.id),
        (KycRecord, KycRecord.user_id),
        (AnchorAccount, AnchorAccount.user_id),
    ):
        for row in db.execute(select(model).where(col == user.id)).scalars():
            for c in model.__table__.columns:
                out.append(str(getattr(row, c.name)))
    return "\n".join(out)


async def test_bvn_pass_stores_ciphertext_and_bidx_never_plain(
    db_session, flag_on, enqueued, monkeypatch
):
    user = _user(db_session)
    ref = _start(db_session, user, address=ADDR)
    _provider(monkeypatch, _result(id_number=BVN))
    await KycService(db=db_session).confirm_verification(reference_id=ref)
    db_session.refresh(user)
    assert user.bvn_ciphertext.startswith("k1:")
    assert user.bvn_bidx == blind_index(BVN)
    assert read_bvn(user, purpose="test") == BVN
    rec = db_session.query(KycRecord).filter_by(provider_reference=ref).one()
    assert rec.status == "success"
    assert rec.id_ciphertext is None
    import re

    text = _all_text(db_session, user).replace(user.phone, "")
    # random hex ids/references can hold a long digit run by chance
    text = re.sub(
        r"KYC-[A-Z]+-[0-9a-f]+|[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}",
        "",
        text,
    )
    assert BVN not in text and not re.search(r"\d{11}", text)
    row = db_session.query(AnchorAccount).filter_by(user_id=user.id).one()
    assert (row.first_name, row.last_name, row.middle_name, row.gender) == (
        "Ada",
        "Obi",
        "Grace",
        "Female",
    )
    assert row.bvn_phone_ciphertext.startswith("k1:")
    assert decrypt_pii(row.bvn_phone_ciphertext) == "08012345678"
    assert row.bvn_phone_masked.endswith("5678")
    assert "0801234" not in row.bvn_phone_masked
    assert row.address_line1 == "12 Marina Road"


async def test_app_bvn_mismatch_fails_id_mismatch(db_session, flag_on, enqueued, monkeypatch):
    user = _user(db_session)
    ref = _start(db_session, user, address=ADDR)
    _provider(monkeypatch, _result(id_number=OTHER_BVN))
    await KycService(db=db_session).confirm_verification(reference_id=ref)
    rec = db_session.query(KycRecord).filter_by(provider_reference=ref).one()
    assert (rec.status, rec.failure_reason) == ("failed", "id_mismatch")
    assert rec.id_ciphertext is None
    db_session.refresh(user)
    assert user.bvn_ciphertext is None and user.kyc_level == KycLevel.tier_1
    assert enqueued == []


async def test_app_bvn_mismatch_on_masked_last_two(db_session, flag_on, enqueued, monkeypatch):
    user = _user(db_session)
    ref = _start(db_session, user, address=ADDR)
    _provider(monkeypatch, _result(id_number=None, masked="•" * 9 + "99"))
    await KycService(db=db_session).confirm_verification(reference_id=ref)
    rec = db_session.query(KycRecord).filter_by(provider_reference=ref).one()
    assert rec.failure_reason == "id_mismatch"


async def test_masked_match_passes(db_session, flag_on, enqueued, monkeypatch):
    user = _user(db_session)
    ref = _start(db_session, user, address=ADDR)
    _provider(monkeypatch, _result(id_number=None))
    await KycService(db=db_session).confirm_verification(reference_id=ref)
    assert db_session.query(KycRecord).filter_by(provider_reference=ref).one().status == "success"


async def test_bvn_in_use_fails(db_session, flag_on, enqueued, monkeypatch):
    other = _user(db_session)
    other.bvn_ciphertext = encrypt_pii(BVN)
    other.bvn_bidx = blind_index(BVN)
    db_session.commit()
    user = _user(db_session)
    ref = _start(db_session, user, address=ADDR)
    _provider(monkeypatch, _result(id_number=BVN))
    await KycService(db=db_session).confirm_verification(reference_id=ref)
    rec = db_session.query(KycRecord).filter_by(provider_reference=ref).one()
    assert (rec.status, rec.failure_reason) == ("failed", "bvn_in_use")
    db_session.refresh(user)
    assert user.bvn_ciphertext is None and user.kyc_level == KycLevel.tier_1
    assert enqueued == []


async def test_bvn_pass_enqueues_open_task_only_when_flag_on(db_session, enqueued, monkeypatch):
    # flag off: id_number is ignored entirely, nothing stored, nothing queued
    user = _user(db_session)
    ref = _start(db_session, user)
    rec = db_session.query(KycRecord).filter_by(provider_reference=ref).one()
    assert rec.id_ciphertext is None
    _provider(monkeypatch, _result(id_number=BVN))
    await KycService(db=db_session).confirm_verification(reference_id=ref)
    db_session.refresh(user)
    assert user.bvn_ciphertext is None
    assert enqueued == []
    # flag on: queued with the user id only
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    user2 = _user(db_session)
    ref2 = _start(db_session, user2, address=ADDR)
    await KycService(db=db_session).confirm_verification(reference_id=ref2)
    assert enqueued == [((str(user2.id),), {})]


async def test_enqueue_failure_does_not_break_confirm(db_session, flag_on, monkeypatch):
    monkeypatch.setattr("app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: None)

    def boom(*a, **kw):
        raise RuntimeError("broker down")

    monkeypatch.setattr("app.workers.tasks.anchor_tasks.open_anchor_account.delay", boom)
    user = _user(db_session)
    ref = _start(db_session, user, address=ADDR)
    _provider(monkeypatch, _result(id_number=BVN))
    rec = await KycService(db=db_session).confirm_verification(reference_id=ref)
    assert rec.status == "success"


async def test_nin_pass_stores_nin_ciphertext(db_session, flag_on, enqueued, monkeypatch):
    user = _user(db_session, kyc=KycLevel.tier_2)
    ref = _start(db_session, user, vt="nin", id_number=NIN)
    _provider(monkeypatch, _result("nin", id_number=NIN, masked="•" * 9 + "44"))
    await KycService(db=db_session).confirm_verification(reference_id=ref)
    db_session.refresh(user)
    assert user.nin_ciphertext.startswith("k1:")
    assert decrypt_pii(user.nin_ciphertext) == NIN
    assert user.nin_bidx == blind_index(NIN)
    assert user.bvn_ciphertext is None
    assert enqueued == []
    assert db_session.query(KycRecord).filter_by(provider_reference=ref).one().id_ciphertext is None


def test_start_requires_profile_fields_when_flag_on(db_session, flag_on):
    user = _user(db_session, dob=None, gender=None)
    with pytest.raises(ProfileIncomplete) as ei:
        _start(db_session, user)
    assert ei.value.fields == ["date_of_birth", "gender", "address"]
    assert db_session.query(KycRecord).count() == 0


def test_start_profile_fields_saved_when_provided(db_session, flag_on):
    user = _user(db_session, dob=None, gender=None)
    _start(db_session, user, date_of_birth=date(1991, 2, 3), gender="male", address=ADDR)
    db_session.refresh(user)
    assert user.date_of_birth == date(1991, 2, 3) and user.gender == "male"
    row = db_session.query(AnchorAccount).filter_by(user_id=user.id).one()
    assert row.address_line1 == "12 Marina Road"
    rec = db_session.query(KycRecord).one()
    assert rec.id_ciphertext.startswith("k1:") and BVN not in rec.id_ciphertext


def test_start_does_not_override_existing_dob_or_gender(db_session, flag_on):
    user = _user(db_session)
    _start(db_session, user, date_of_birth=date(2000, 1, 1), gender="male", address=ADDR)
    db_session.refresh(user)
    assert user.date_of_birth == date(1990, 1, 1) and user.gender == "female"


def test_start_requires_id_number_when_flag_on(db_session, flag_on):
    user = _user(db_session)
    with pytest.raises(ProfileIncomplete) as ei:
        _start(db_session, user, id_number=None, address=ADDR)
    assert ei.value.fields == ["id_number"]


def test_start_ignores_profile_fields_when_flag_off(db_session):
    user = _user(db_session, dob=date(1990, 1, 1), gender=None)
    ref = _start(db_session, user, id_number=None)
    assert ref.startswith("KYC-BVN-")
    assert db_session.query(AnchorAccount).count() == 0


async def test_second_pass_same_bvn_keeps_stored_identity(
    db_session, flag_on, enqueued, monkeypatch
):
    user = _user(db_session)
    ref1 = _start(db_session, user, address=ADDR)
    ref2 = _start(db_session, user, address=ADDR)
    _provider(monkeypatch, _result(id_number=BVN))
    svc = KycService(db=db_session)
    await svc.confirm_verification(reference_id=ref1)
    db_session.refresh(user)
    token = user.bvn_ciphertext
    row = db_session.query(AnchorAccount).filter_by(user_id=user.id).one()
    row.first_name = "Edited"
    db_session.commit()
    _provider(monkeypatch, _result(id_number=BVN, identity_first_name="Other"))
    rec2 = await svc.confirm_verification(reference_id=ref2)
    assert rec2.status == "success" and rec2.id_ciphertext is None
    db_session.refresh(user)
    db_session.refresh(row)
    assert user.bvn_ciphertext == token
    assert row.first_name == "Edited"
    assert len(enqueued) == 1


async def test_second_pass_different_bvn_fails_id_mismatch(
    db_session, flag_on, enqueued, monkeypatch
):
    user = _user(db_session)
    ref1 = _start(db_session, user, address=ADDR)
    ref2 = _start(db_session, user, id_number=OTHER_BVN, address=ADDR)
    svc = KycService(db=db_session)
    _provider(monkeypatch, _result(id_number=BVN))
    await svc.confirm_verification(reference_id=ref1)
    db_session.refresh(user)
    token = user.bvn_ciphertext
    _provider(monkeypatch, _result(id_number=OTHER_BVN))
    rec2 = await svc.confirm_verification(reference_id=ref2)
    assert (rec2.status, rec2.failure_reason) == ("failed", "id_mismatch")
    db_session.refresh(user)
    assert user.bvn_ciphertext == token and user.bvn_bidx == blind_index(BVN)


async def test_nin_second_pass_different_fails(db_session, flag_on, enqueued, monkeypatch):
    user = _user(db_session, kyc=KycLevel.tier_2)
    user.nin_ciphertext = encrypt_pii(NIN)
    user.nin_bidx = blind_index(NIN)
    db_session.commit()
    ref = _start(db_session, user, vt="nin", id_number="33333333355")
    _provider(monkeypatch, _result("nin", id_number="33333333355"))
    rec = await KycService(db=db_session).confirm_verification(reference_id=ref)
    assert rec.failure_reason == "id_mismatch"


async def test_enqueue_happens_before_spend_lock_work(db_session, flag_on, enqueued, monkeypatch):
    def boom(self, **kw):
        raise RuntimeError("wallet down")

    monkeypatch.setattr(
        "app.services.wallet_service.WalletService.clear_spend_lock_if_within_cap", boom
    )
    user = _user(db_session)
    ref = _start(db_session, user, address=ADDR)
    _provider(monkeypatch, _result(id_number=BVN))
    with pytest.raises(RuntimeError):
        await KycService(db=db_session).confirm_verification(reference_id=ref)
    assert enqueued == [((str(user.id),), {})]


async def test_bvn_started_outside_gate_passes_on_todays_path(db_session, enqueued, monkeypatch):
    """Phase 7: the gate is decided at start. A BVN check started outside it
    (before the flag, or before the public switch) passes on today's path when
    the gate opens mid-flight: no BVN kept, no account queued. The user is then
    tier 2 without a stored BVN and opens an account by L5 activation."""
    user = _user(db_session)
    ref = _start(db_session, user, id_number=None)  # started before the flag
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    _provider(monkeypatch, _result(id_number=BVN))
    rec = await KycService(db=db_session).confirm_verification(reference_id=ref)
    assert rec.status == "success"
    db_session.refresh(user)
    assert user.bvn_ciphertext is None and user.bvn_bidx is None
    assert user.kyc_level == KycLevel.tier_2
    assert enqueued == []


async def test_bvn_started_inside_gate_still_opens_after_gate_closes(
    db_session, flag_on, enqueued, monkeypatch
):
    """The start decision stands: the AnchorAccount row was created at start, so
    the account still opens even if the user leaves the staff list meanwhile."""
    user = _user(db_session)
    ref = _start(db_session, user, address=ADDR)
    monkeypatch.setattr("app.services.anchor_rollout._DEFAULT_MODE", "off")
    _provider(monkeypatch, _result(id_number=BVN))
    rec = await KycService(db=db_session).confirm_verification(reference_id=ref)
    assert rec.status == "success"
    assert enqueued == [((str(user.id),), {})]


async def test_nin_in_use_checked_on_dojah_id_without_app_id(db_session, enqueued, monkeypatch):
    other = _user(db_session)
    other.nin_ciphertext = encrypt_pii(NIN)
    other.nin_bidx = blind_index(NIN)
    db_session.commit()
    user = _user(db_session, kyc=KycLevel.tier_2)
    ref = _start(db_session, user, vt="nin", id_number=None)
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    _provider(monkeypatch, _result("nin", id_number=NIN, masked="•" * 9 + "44"))
    rec = await KycService(db=db_session).confirm_verification(reference_id=ref)
    assert (rec.status, rec.failure_reason) == ("failed", "nin_in_use")


async def test_bidx_race_becomes_bvn_in_use(db_session, flag_on, enqueued, monkeypatch):
    other = _user(db_session)
    other.bvn_ciphertext = encrypt_pii(BVN)
    other.bvn_bidx = blind_index(BVN)
    db_session.commit()
    user = _user(db_session)
    ref = _start(db_session, user, address=ADDR)
    _provider(monkeypatch, _result(id_number=BVN))
    # Simulate the other user committing after our L4 check.
    monkeypatch.setattr(KycService, "_in_use", lambda self, *a, **kw: None)
    rec = await KycService(db=db_session).confirm_verification(reference_id=ref)
    assert (rec.status, rec.failure_reason) == ("failed", "bvn_in_use")
    assert rec.liveness_passed is True and rec.face_match is True
    assert rec.face_match_confidence == 100 and rec.masked_id == "•" * 9 + "11"
    db_session.refresh(user)
    assert user.bvn_ciphertext is None and user.kyc_level == KycLevel.tier_1
    assert enqueued == []


async def test_fake_provider_echoes_started_bvn(db_session, flag_on, enqueued):
    user = _user(db_session)
    ref = _start(db_session, user, address=ADDR)  # real fake provider (FORCE_FAKE)
    rec = await KycService(db=db_session).confirm_verification(reference_id=ref)
    assert rec.status == "success"
    db_session.refresh(user)
    assert user.bvn_bidx == blind_index(BVN)


# --- Staging-only Dojah sandbox BVN alias (L1 only). Digits are made up. ---

SANDBOX_TYPED = "11111111122"
SANDBOX_RETURNED = "99999999901"


@pytest.fixture
def sandbox_alias(monkeypatch):
    from pydantic import SecretStr

    monkeypatch.setattr(settings, "ENVIRONMENT", "staging")
    monkeypatch.setattr(settings, "DOJAH_ENVIRONMENT", "sandbox")
    monkeypatch.setattr(
        settings, "DOJAH_SANDBOX_BVN_ALIASES", SecretStr(f"{SANDBOX_TYPED}:{SANDBOX_RETURNED}")
    )


async def test_sandbox_alias_passes_l1_and_stores_returned_bvn(
    db_session, flag_on, enqueued, sandbox_alias, monkeypatch
):
    user = _user(db_session)
    ref = _start(db_session, user, id_number=SANDBOX_TYPED, address=ADDR)
    _provider(monkeypatch, _result(id_number=SANDBOX_RETURNED))
    await KycService(db=db_session).confirm_verification(reference_id=ref)
    rec = db_session.query(KycRecord).filter_by(provider_reference=ref).one()
    assert rec.status == "success"
    db_session.refresh(user)
    # The BVN Dojah returned owns the identity Anchor checks, so it is stored.
    assert user.bvn_bidx == blind_index(SANDBOX_RETURNED)
    assert read_bvn(user, purpose="test") == SANDBOX_RETURNED
    assert len(enqueued) == 1


async def test_sandbox_alias_does_not_rescue_a_non_alias_mismatch(
    db_session, flag_on, enqueued, sandbox_alias, monkeypatch
):
    user = _user(db_session)
    ref = _start(db_session, user, id_number=BVN, address=ADDR)
    _provider(monkeypatch, _result(id_number=SANDBOX_RETURNED))
    await KycService(db=db_session).confirm_verification(reference_id=ref)
    rec = db_session.query(KycRecord).filter_by(provider_reference=ref).one()
    assert (rec.status, rec.failure_reason) == ("failed", "id_mismatch")


async def test_sandbox_alias_needs_the_exact_returned_bvn(
    db_session, flag_on, enqueued, sandbox_alias, monkeypatch
):
    user = _user(db_session)
    ref = _start(db_session, user, id_number=SANDBOX_TYPED, address=ADDR)
    _provider(monkeypatch, _result(id_number=OTHER_BVN))
    await KycService(db=db_session).confirm_verification(reference_id=ref)
    rec = db_session.query(KycRecord).filter_by(provider_reference=ref).one()
    assert rec.failure_reason == "id_mismatch"


async def test_sandbox_alias_l4_uses_returned_bvn(
    db_session, flag_on, enqueued, sandbox_alias, monkeypatch
):
    other = _user(db_session)
    other.bvn_ciphertext = encrypt_pii(SANDBOX_RETURNED)
    other.bvn_bidx = blind_index(SANDBOX_RETURNED)
    db_session.commit()
    user = _user(db_session)
    ref = _start(db_session, user, id_number=SANDBOX_TYPED, address=ADDR)
    _provider(monkeypatch, _result(id_number=SANDBOX_RETURNED))
    await KycService(db=db_session).confirm_verification(reference_id=ref)
    rec = db_session.query(KycRecord).filter_by(provider_reference=ref).one()
    assert rec.failure_reason == "bvn_in_use"


async def test_sandbox_alias_ignored_at_runtime_in_production(
    db_session, flag_on, enqueued, sandbox_alias, monkeypatch
):
    # Defence in depth: even if the value were somehow loaded, production
    # (or a non-sandbox Dojah) never applies it.
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    user = _user(db_session)
    ref = _start(db_session, user, id_number=SANDBOX_TYPED, address=ADDR)
    _provider(monkeypatch, _result(id_number=SANDBOX_RETURNED))
    await KycService(db=db_session).confirm_verification(reference_id=ref)
    rec = db_session.query(KycRecord).filter_by(provider_reference=ref).one()
    assert rec.failure_reason == "id_mismatch"


async def test_sandbox_alias_ignored_at_runtime_off_the_sandbox_host(
    db_session, flag_on, enqueued, sandbox_alias, monkeypatch
):
    monkeypatch.setattr(settings, "DOJAH_ENVIRONMENT", "production")
    user = _user(db_session)
    ref = _start(db_session, user, id_number=SANDBOX_TYPED, address=ADDR)
    _provider(monkeypatch, _result(id_number=SANDBOX_RETURNED))
    await KycService(db=db_session).confirm_verification(reference_id=ref)
    rec = db_session.query(KycRecord).filter_by(provider_reference=ref).one()
    assert rec.failure_reason == "id_mismatch"


async def test_sandbox_alias_reverification_keeps_identity_and_does_not_reopen(
    db_session, flag_on, enqueued, sandbox_alias, monkeypatch
):
    user = _user(db_session)
    ref = _start(db_session, user, id_number=SANDBOX_TYPED, address=ADDR)
    ref2 = _start(db_session, user, id_number=SANDBOX_TYPED, address=ADDR)
    _provider(monkeypatch, _result(id_number=SANDBOX_RETURNED))
    await KycService(db=db_session).confirm_verification(reference_id=ref)
    assert len(enqueued) == 1
    await KycService(db=db_session).confirm_verification(reference_id=ref2)
    rec2 = db_session.query(KycRecord).filter_by(provider_reference=ref2).one()
    assert rec2.status == "success"
    db_session.refresh(user)
    assert user.bvn_bidx == blind_index(SANDBOX_RETURNED)
    assert len(enqueued) == 1


async def test_failed_bvn_record_reconfirmed_stays_failed(db_session, flag_on, enqueued, monkeypatch):
    """_fail clears the app ID; a second confirm of that record must not pass
    on the no-app-ID path (security review of ad55b9d)."""
    user = _user(db_session)
    ref = _start(db_session, user, address=ADDR)
    _provider(monkeypatch, _result(id_number=OTHER_BVN, masked="•" * 9 + "33"))
    rec = await KycService(db=db_session).confirm_verification(reference_id=ref)
    assert (rec.status, rec.failure_reason) == ("failed", "id_mismatch")
    rec2 = await KycService(db=db_session).confirm_verification(reference_id=ref)
    assert rec2.status == "failed"
    db_session.refresh(user)
    assert user.kyc_level == KycLevel.tier_1 and user.bvn_bidx is None
    assert enqueued == []


async def test_bvn_outside_gate_still_checks_dojah_id_in_use(db_session, enqueued, monkeypatch):
    other = _user(db_session)
    other.bvn_ciphertext = encrypt_pii(BVN)
    other.bvn_bidx = blind_index(BVN)
    db_session.commit()
    user = _user(db_session)
    ref = _start(db_session, user, id_number=None)
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    _provider(monkeypatch, _result(id_number=BVN))
    rec = await KycService(db=db_session).confirm_verification(reference_id=ref)
    assert (rec.status, rec.failure_reason) == ("failed", "bvn_in_use")


async def test_bvn_pass_sets_full_name_and_gender_from_the_bvn_record(
    db_session, flag_on, enqueued, monkeypatch
):
    """Gap 19 (Adebayo: "Lock it (A)"): after a BVN pass the profile name is the
    BVN legal name (first, middle, last, title case) and gender is the BVN's."""
    user = _user(db_session, gender="male")  # typed earlier, BVN says Female
    ref = _start(db_session, user, address=ADDR)
    _provider(monkeypatch, _result(id_number=BVN, identity_first_name="ADA",
                                   identity_middle_name="grace", identity_last_name="OBI"))
    await KycService(db=db_session).confirm_verification(reference_id=ref)
    db_session.refresh(user)
    assert user.full_name == "Ada Grace Obi"
    assert user.gender == "female"


async def test_bvn_pass_without_names_keeps_the_typed_name(
    db_session, flag_on, enqueued, monkeypatch
):
    user = _user(db_session)
    ref = _start(db_session, user, address=ADDR)
    _provider(monkeypatch, _result(id_number=BVN, identity_first_name=None,
                                   identity_last_name=None, identity_middle_name=None,
                                   identity_gender=None))
    await KycService(db=db_session).confirm_verification(reference_id=ref)
    db_session.refresh(user)
    assert user.full_name == "Ada Obi" and user.gender == "female"
