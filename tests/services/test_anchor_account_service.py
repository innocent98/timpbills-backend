import asyncio
import base64
from datetime import date, datetime, timedelta, UTC
from uuid import uuid4

import pytest
from loguru import logger
from pydantic import TypeAdapter, ValidationError

from app.core.config import settings
from app.core.pii_access import PiiMissing, read_bvn
from app.core.pii_crypto import blind_index, encrypt_pii
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus as S
from app.db.models.otp import OtpCode
from app.db.models.user import User
from app.integrations.anchor.errors import AnchorError
from app.integrations.anchor.errors import AnchorUnavailable
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.anchor.schemas import Customer, CustomerInput
from app.schemas.anchor_account import AddressIn
from app.services.anchor_account_service import AnchorAccountService

BVN = "22222222211"
LISTED_BVN = "22222222200"
ADDR = AddressIn(line1="12 Marina Road", city="Ikeja", state="Lagos")


@pytest.fixture(autouse=True)
def _pii_keys(monkeypatch):
    monkeypatch.setattr(
        settings, "PII_ENCRYPTION_KEYS", "k1:" + base64.b64encode(b"\x01" * 32).decode()
    )
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k1")
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", "b" * 40)


@pytest.fixture
def log_lines():
    records: list[tuple[str, str]] = []
    sink = logger.add(
        lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG"
    )
    yield records
    logger.remove(sink)


@pytest.fixture
def dispatched(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(
        "app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: calls.append(kw)
    )
    return calls


def _user(db, *, bvn=True, dob=True, phone=None) -> User:
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=phone or f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Grace Obi",
        password_hash="x",
        gender="female",
        date_of_birth=date(1995, 3, 4) if dob else None,
        bvn_ciphertext=encrypt_pii(BVN) if bvn else None,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _ready(db, **kw):
    user = _user(db, **kw)
    fake = FakeAnchorClient()
    svc = AnchorAccountService(db, fake)
    svc.ensure_row(user, address=ADDR, gender=None)
    return user, fake, svc


def _row(db, user) -> AnchorAccount:
    db.expire_all()
    return db.query(AnchorAccount).filter_by(user_id=user.id).one()


def _past(db, user):
    row = _row(db, user)
    row.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()


def _adv(svc, user):
    return asyncio.run(svc.advance(user.id))


def test_address_validation():
    with pytest.raises(ValidationError):
        AddressIn(line1="ab", city="Ikeja", state="Lagos")
    with pytest.raises(ValidationError):
        AddressIn(line1="12 Marina", city="Ikeja", state="Narnia")
    with pytest.raises(ValidationError):
        AddressIn(line1="12 Marina", city="Ikeja", state="Lagos", postal_code="1234")
    assert AddressIn(line1="12 Marina", city="Ikeja", state="fct").state == "FCT"


def test_awaiting_bvn_stays_until_requirements_met(db_session):
    user = _user(db_session, bvn=False)
    svc = AnchorAccountService(db_session, FakeAnchorClient())
    svc.ensure_row(user, address=ADDR, gender=None)
    assert _adv(svc, user).status == S.awaiting_bvn


def test_happy_path_reaches_active(db_session, dispatched):
    user, fake, svc = _ready(db_session)
    acct = _adv(svc, user)
    assert acct.status == S.active
    row = _row(db_session, user)
    assert row.customer_id and row.deposit_account_id
    assert len(row.account_number) == 10
    assert row.bank_name == "PROVIDUS BANK" and row.bank_code == "000023"
    assert len(dispatched) == 1
    assert dispatched[0]["event"].value == "anchor_account_opened"
    assert dispatched[0]["context"]["account_number"] == row.account_number
    # step-by-step also works
    assert _adv(svc, user).status == S.active
    assert len(dispatched) == 1


def test_advance_is_idempotent_when_active(db_session, dispatched):
    user, fake, svc = _ready(db_session)
    _adv(svc, user)
    n_customers = len(fake._customers)
    for _ in range(3):
        assert _adv(svc, user).status == S.active
    assert len(fake._customers) == n_customers
    assert len(dispatched) == 1


def test_noop_states(db_session):
    user, fake, svc = _ready(db_session)
    for st in (S.frozen, S.kyc_rejected, S.phone_reverify):
        row = _row(db_session, user)
        row.status = st
        db_session.commit()
        assert _adv(svc, user).status == st
    assert fake._customers == {}


@pytest.mark.parametrize("bvn_phone", ["+2348031234567", "2348031234567", "08031234567"])
def test_phone_match_normalisation_proceeds(db_session, bvn_phone):
    user, fake, svc = _ready(db_session, phone="08031234567")
    row = _row(db_session, user)
    row.bvn_phone_ciphertext = encrypt_pii(bvn_phone)
    db_session.commit()
    assert _adv(svc, user).status == S.active


def test_phone_login_plus234_vs_bvn_local_matches(db_session):
    user, fake, svc = _ready(db_session, phone="+2348031234567")
    row = _row(db_session, user)
    row.bvn_phone_ciphertext = encrypt_pii("08031234567")
    db_session.commit()
    assert _adv(svc, user).status == S.active


def test_phone_mismatch_uses_the_bvn_phone_with_no_code_step(db_session):
    """The BVN phone differs from the login phone: Anchor gets the BVN phone
    (its docs want name and phone to match the BVN). No OTP, no phone_reverify;
    the login phone is untouched."""
    user, fake, svc = _ready(db_session, phone="+2348031234567")
    row = _row(db_session, user)
    row.bvn_phone_ciphertext = encrypt_pii("08099998888")
    db_session.commit()
    acct = _adv(svc, user)
    assert acct.status == S.active
    (inp,) = fake._customer_inputs.values()
    assert inp.phone_local == "08099998888"
    assert _row(db_session, user).kyc_phone == "08099998888"
    db_session.refresh(user)
    assert user.phone == "+2348031234567"
    assert db_session.query(OtpCode).filter_by(user_id=user.id).count() == 0


def _customer_with_login_phone(db, user, fake, *, status=S.customer_pending):
    """An Anchor customer created earlier with the LOGIN phone (as before this fix)."""
    row = _row(db, user)
    cust = asyncio.run(
        fake.create_customer(
            CustomerInput(
                first_name="Ada",
                last_name="Obi",
                email=user.email,
                phone_local="08031234567",
                address_line1="12 Marina Road",
                city="Ikeja",
                state="Lagos",
                user_ref=str(user.id),
            )
        )
    )
    row.customer_id = cust.id
    row.kyc_phone = "08031234567"
    row.bvn_phone_ciphertext = encrypt_pii("08099998888")
    row.status = status
    db.commit()
    return cust


def test_existing_customer_phone_is_updated_to_the_bvn_phone_before_verify(db_session):
    user, fake, svc = _ready(db_session, phone="+2348031234567")
    cust = _customer_with_login_phone(db_session, user, fake)
    assert _adv(svc, user).status == S.active
    assert fake._customer_inputs[cust.id].phone_local == "08099998888"
    assert _row(db_session, user).kyc_phone == "08099998888"


def test_phone_update_refused_after_kyc_submitted_still_goes_on_to_verify(db_session):
    user, fake, svc = _ready(db_session, phone="+2348031234567")
    cust = _customer_with_login_phone(db_session, user, fake)
    fake._submitted.add(cust.id)  # Anchor: "Kyc information already submitted"
    acct = _adv(svc, user)
    assert acct.status != S.phone_reverify
    assert fake._customer_inputs[cust.id].phone_local == "08031234567"


def test_phone_update_failure_is_a_retry_not_a_rejection(db_session):
    user, fake, svc = _ready(db_session, phone="+2348031234567")
    _customer_with_login_phone(db_session, user, fake)
    fake.fail_next(500)
    acct = _adv(svc, user)
    assert acct.status == S.kyc_error
    assert acct.last_error.startswith("update_phone_failed")


def test_row_parked_in_reverify_by_our_precheck_moves_on_by_itself(db_session):
    """Rows parked at the old code screen (our own precheck, no Anchor reason)
    continue once the fix is live, with no code from the user."""
    user, fake, svc = _ready(db_session, phone="+2348031234567")
    cust = _customer_with_login_phone(db_session, user, fake, status=S.phone_reverify)
    assert _row(db_session, user).rejection_reason is None
    assert _adv(svc, user).status == S.active
    assert fake._customer_inputs[cust.id].phone_local == "08099998888"


def test_row_rejected_by_anchor_for_phone_stays_for_the_user(db_session):
    user, fake, svc = _ready(db_session)
    fake.set_kyc_outcome("rejected_phone")
    assert _adv(svc, user).status == S.phone_reverify
    assert _row(db_session, user).rejection_reason  # Anchor's own reason: not ours to skip
    assert _adv(svc, user).status == S.phone_reverify


def test_anchor_reject_phone_goes_to_reverify(db_session):
    user, fake, svc = _ready(db_session)
    fake.set_kyc_outcome("rejected_phone")
    assert _adv(svc, user).status == S.phone_reverify


def test_anchor_reject_other_goes_to_kyc_rejected(db_session):
    user, fake, svc = _ready(db_session)
    fake.set_kyc_outcome("rejected_other")
    assert _adv(svc, user).status == S.kyc_rejected
    assert "Identity details" in _row(db_session, user).rejection_reason


def test_approved_with_tier1_level_advances(db_session):
    user, fake, svc = _ready(db_session)
    _adv(svc, user)
    cid = _row(db_session, user).customer_id
    assert fake._customers[cid].verification_level == "TIER_1"
    assert fake._customers[cid].verification_status == "approved"


def test_pending_status_waits(db_session):
    user, fake, svc = _ready(db_session)
    fake.set_kyc_outcome("pending")
    assert _adv(svc, user).status == S.kyc_pending
    fake._customers[_row(db_session, user).customer_id] = Customer(
        id=_row(db_session, user).customer_id, verification_status="approved"
    )
    assert _adv(svc, user).status == S.active


def test_kyc_error_backs_off_and_retries(db_session, log_lines):
    user, fake, svc = _ready(db_session)
    fake.set_kyc_outcome("error")
    assert _adv(svc, user).status == S.kyc_error
    row = _row(db_session, user)
    assert row.attempts == 1
    t0 = row.next_attempt_at.replace(tzinfo=None)
    assert timedelta(minutes=1) < t0 - datetime.utcnow() <= timedelta(minutes=2, seconds=5)
    # not due yet: no-op
    _adv(svc, user)
    assert _row(db_session, user).attempts == 1
    expected = [5, 15, 60]
    for i, mins in enumerate(expected, start=2):
        _past(db_session, user)
        assert _adv(svc, user).status == S.kyc_error
        row = _row(db_session, user)
        assert row.attempts == i
        delta = row.next_attempt_at.replace(tzinfo=None) - datetime.utcnow()
        assert timedelta(minutes=mins - 1) < delta <= timedelta(minutes=mins, seconds=5)
    assert not [r for r in log_lines if "anchor_account_stuck" in r[1]]
    _past(db_session, user)
    assert _adv(svc, user).status == S.kyc_error
    assert any(lvl == "ERROR" and "anchor_account_stuck" in m for lvl, m in log_lines)
    assert _row(db_session, user).next_attempt_at is None
    # stuck: further advances do nothing
    before = len([r for r in log_lines if "anchor_account_stuck" in r[1]])
    _adv(svc, user)
    assert len([r for r in log_lines if "anchor_account_stuck" in r[1]]) == before


def test_kyc_error_recovers_when_anchor_approves(db_session, dispatched):
    user, fake, svc = _ready(db_session)
    fake.set_kyc_outcome("error")
    _adv(svc, user)
    cid = _row(db_session, user).customer_id
    fake._customers[cid] = Customer(id=cid, verification_status="approved")
    _past(db_session, user)
    assert _adv(svc, user).status == S.active
    assert _row(db_session, user).attempts == 0
    assert len(dispatched) == 1


def test_master_unfunded_is_kyc_error_not_rejected(db_session):
    user, fake, svc = _ready(db_session)
    fake.set_master_unfunded(True)
    assert _adv(svc, user).status == S.kyc_error
    assert _row(db_session, user).rejection_reason is None
    fake.set_master_unfunded(False)
    _past(db_session, user)
    assert _adv(svc, user).status == S.active


class _LandsThenTimesOut(FakeAnchorClient):
    """First create_customer reaches Anchor but the caller sees a timeout."""

    def __init__(self):
        super().__init__()
        self.armed = True

    async def create_customer(self, c):
        cust = await super().create_customer(c)
        if self.armed:
            self.armed = False
            raise AnchorUnavailable(504, "HTTP 504")
        return cust


def test_create_customer_timeout_then_retry_reuses_or_recreates(db_session):
    user = _user(db_session)
    fake = _LandsThenTimesOut()
    svc = AnchorAccountService(db_session, fake)
    svc.ensure_row(user, address=ADDR, gender=None)
    assert _adv(svc, user).status == S.kyc_error
    assert _row(db_session, user).customer_id is None
    _past(db_session, user)
    assert _adv(svc, user).status == S.active
    assert len(fake._customers) == 1
    assert _row(db_session, user).customer_id == next(iter(fake._customers))


def test_create_timeout_before_landing_recreates(db_session):
    user, fake, svc = _ready(db_session)
    fake.fail_next(504)
    assert _adv(svc, user).status == S.kyc_error
    assert fake._customers == {}
    _past(db_session, user)
    assert _adv(svc, user).status == S.active
    assert len(fake._customers) == 1


def test_email_in_use_but_not_ours_is_unlinked_error(db_session, log_lines):
    user, fake, svc = _ready(db_session)

    async def _other():
        from app.integrations.anchor.schemas import CustomerInput

        await fake.create_customer(
            CustomerInput(
                first_name="X",
                last_name="Y",
                email=user.email,
                phone_local="08000000000",
                address_line1="1 A Street",
                city="Ikeja",
                state="Lagos",
                user_ref="someone-else",
            )
        )

    asyncio.run(_other())
    assert _adv(svc, user).status == S.kyc_error
    row = _row(db_session, user)
    assert row.last_error == "customer_exists_unlinked"
    assert row.customer_id is None
    assert any(lvl == "ERROR" and "anchor_account_stuck" in m for lvl, m in log_lines)


def test_recovery_never_stores_listed_bvn(db_session, log_lines):
    user = _user(db_session)
    fake = _LandsThenTimesOut()
    svc = AnchorAccountService(db_session, fake)
    svc.ensure_row(user, address=ADDR, gender=None)
    _adv(svc, user)
    _past(db_session, user)
    _adv(svc, user)
    row = _row(db_session, user)
    cols = [str(getattr(row, c.name)) for c in row.__table__.columns]
    cols += [str(getattr(user, c.name)) for c in user.__table__.columns]
    assert not any(LISTED_BVN in c or BVN in c for c in cols)
    assert not any(LISTED_BVN in m or BVN in m for _, m in log_lines)


def test_number_not_ready_stays_number_pending(db_session, dispatched):
    user, fake, svc = _ready(db_session)
    fake.number_after_polls(1)
    assert _adv(svc, user).status == S.number_pending
    assert _row(db_session, user).deposit_account_id
    assert dispatched == []
    assert _adv(svc, user).status == S.active
    assert len(dispatched) == 1


def test_bvn_decrypt_writes_audit_line_without_value(db_session, log_lines):
    user = _user(db_session)
    assert read_bvn(user, purpose="anchor_kyc_verify") == BVN
    lines = [m for _, m in log_lines if "pii_access" in m]
    assert len(lines) == 1
    assert "field=bvn" in lines[0] and "purpose=anchor_kyc_verify" in lines[0]
    assert str(user.id) in lines[0] and BVN not in lines[0]


def test_read_bvn_missing_raises(db_session):
    with pytest.raises(PiiMissing):
        read_bvn(_user(db_session, bvn=False), purpose="x")


def test_advance_never_logs_bvn(db_session, log_lines, dispatched):
    user, fake, svc = _ready(db_session)
    _adv(svc, user)
    assert not any(BVN in m for _, m in log_lines)


def test_ensure_row_create_or_update(db_session):
    user = _user(db_session)
    svc = AnchorAccountService(db_session, FakeAnchorClient())
    row = svc.ensure_row(user, address=None, gender=None)
    assert row.status == S.awaiting_bvn and row.address_line1 is None
    row2 = svc.ensure_row(user, address=ADDR, gender="Female")
    assert row2.id == row.id
    assert (row2.address_line1, row2.city, row2.state, row2.gender) == (
        "12 Marina Road",
        "Ikeja",
        "Lagos",
        "Female",
    )


def test_row_names_override_full_name_split(db_session):
    user, fake, svc = _ready(db_session)
    row = _row(db_session, user)
    row.first_name, row.last_name, row.middle_name = "Chinedu", "Okafor", "Emeka"
    db_session.commit()
    _adv(svc, user)
    inp = next(iter(fake._customer_inputs.values()))
    assert (inp.first_name, inp.last_name, inp.middle_name) == ("Chinedu", "Okafor", "Emeka")


def test_full_name_split_fallback(db_session):
    user, fake, svc = _ready(db_session)
    _adv(svc, user)
    inp = next(iter(fake._customer_inputs.values()))
    assert (inp.first_name, inp.last_name, inp.middle_name) == ("Ada", "Obi", "Grace")
    assert inp.phone_local.startswith("0") and len(inp.phone_local) == 11


def test_notification_event_registered_and_copy():
    from app.integrations.email.renderer import render_email
    from app.services.notification_service import (
        _EMAIL_TEMPLATES,
        EVENT_CATEGORY,
        NotificationCategory,
        NotificationEvent,
        _email_subject,
        _push_copy,
    )

    e = NotificationEvent.anchor_account_opened
    assert EVENT_CATEGORY[e] == NotificationCategory.transaction_alerts
    ctx = {"account_number": "2614785318", "bank_name": "Providus Bank"}
    copy = _push_copy(e, ctx)
    assert (
        copy.body
        == "Your Timpbills account is ready. Account number 2614785318, Providus Bank. Share it to receive money from any bank."
    )
    html, text = render_email(_EMAIL_TEMPLATES[e], ctx)
    for s in (copy.title, copy.body, _email_subject(e, ctx), html, text):
        assert "—" not in s and "–" not in s
    assert "2614785318" in html and "2614785318" in text


class _AccountLandsThenTimesOut(FakeAnchorClient):
    def __init__(self):
        super().__init__()
        self.armed = True

    async def create_deposit_account(self, customer_id):
        acct = await super().create_deposit_account(customer_id)
        if self.armed:
            self.armed = False
            raise AnchorUnavailable(504, "HTTP 504")
        return acct


def test_deposit_create_timeout_then_retry_reuses_existing_account(db_session, dispatched):
    user = _user(db_session)
    fake = _AccountLandsThenTimesOut()
    svc = AnchorAccountService(db_session, fake)
    svc.ensure_row(user, address=ADDR, gender=None)
    assert _adv(svc, user).status == S.account_pending
    assert len(fake._accounts) == 1
    assert _adv(svc, user).status == S.active
    row = _row(db_session, user)
    assert len(fake._accounts) == 1
    assert row.deposit_account_id == next(iter(fake._accounts))
    assert len(dispatched) == 1


class _ProductOff(FakeAnchorClient):
    async def create_deposit_account(self, customer_id):
        raise AnchorError(
            412,
            "SAVINGS product is not enabled in this organization. ref 12345678901 ada@example.com",
        )


def test_refusal_reason_is_kept_and_logged_once(db_session, dispatched, log_lines):
    user = _user(db_session)
    svc = AnchorAccountService(db_session, _ProductOff())
    svc.ensure_row(user, address=ADDR, gender=None)
    _adv(svc, user)
    _adv(svc, user)
    row = _row(db_session, user)
    assert row.status == S.account_pending
    assert "status=412" in row.last_error
    assert "SAVINGS product is not enabled" in row.last_error
    assert "12345678901" not in row.last_error  # digit runs are masked
    assert "ada@example.com" not in row.last_error
    refused = [line for line in log_lines if "anchor_account_refused" in str(line)]
    assert len(refused) == 1 and "SAVINGS product is not enabled" in str(refused[0])


class _VerifyRefused(FakeAnchorClient):
    async def verify_customer_tier2(self, customer_id, **kwargs):
        raise AnchorError(400, "date of birth 1990-01-01 does not match ADA OBI")


def test_verify_refusal_keeps_the_status_only(db_session, dispatched, log_lines):
    user = _user(db_session)
    svc = AnchorAccountService(db_session, _VerifyRefused())
    svc.ensure_row(user, address=ADDR, gender=None)
    _adv(svc, user)
    row = _row(db_session, user)
    assert row.last_error == "verify_failed status=400"
    assert not any("ADA OBI" in str(line) for line in log_lines)


def _spy(fake):
    calls: list[str] = []
    for name in (
        "create_customer",
        "verify_customer_tier2",
        "create_deposit_account",
        "get_customer",
        "list_customer_deposit_accounts",
        "get_account_numbers",
    ):
        orig = getattr(fake, name)

        def wrap(*a, _o=orig, _n=name, **k):
            calls.append(_n)
            return _o(*a, **k)

        setattr(fake, name, wrap)
    return calls


def test_live_lease_makes_advance_a_noop(db_session):
    user, fake, svc = _ready(db_session)
    calls = _spy(fake)
    row = _row(db_session, user)
    row.lease_until = datetime.now(UTC) + timedelta(seconds=60)
    db_session.commit()
    _adv(svc, user)
    assert calls == [] and fake._customers == {}
    assert _row(db_session, user).lease_until is not None  # not ours: untouched


def test_expired_lease_is_taken_and_cleared(db_session, dispatched):
    user, fake, svc = _ready(db_session)
    row = _row(db_session, user)
    row.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    db_session.commit()
    assert _adv(svc, user).status == S.active
    assert _row(db_session, user).lease_until is None


class _ReentrantFake(FakeAnchorClient):
    """Runs a second advance while the first is inside an Anchor call."""

    svc = None
    user_id = None
    nested: list = []

    async def create_customer(self, c):
        self.nested.append(await self.svc.advance(self.user_id))
        return await super().create_customer(c)

    async def verify_customer_tier2(self, *a, **k):
        self.nested.append(await self.svc.advance(self.user_id))
        return await super().verify_customer_tier2(*a, **k)

    async def create_deposit_account(self, customer_id):
        self.nested.append(await self.svc.advance(self.user_id))
        return await super().create_deposit_account(customer_id)


def test_concurrent_advance_makes_no_duplicate_calls(db_session, dispatched):
    user = _user(db_session)
    fake = _ReentrantFake()
    fake.nested = []
    svc = AnchorAccountService(db_session, fake)
    fake.svc, fake.user_id = svc, user.id
    svc.ensure_row(user, address=ADDR, gender=None)
    calls = _spy(fake)
    assert _adv(svc, user).status == S.active
    assert len(fake.nested) == 3  # one nested attempt per mutating call
    assert calls.count("create_customer") == 1
    assert calls.count("verify_customer_tier2") == 1
    assert calls.count("create_deposit_account") == 1
    assert len(fake._customers) == 1 and len(fake._accounts) == 1
    assert len(fake.bvn_registry) == 1
    assert len(dispatched) == 1
    assert _row(db_session, user).lease_until is None


def test_lease_cleared_when_anchor_call_raises_unexpectedly(db_session):
    user, fake, svc = _ready(db_session)

    async def boom(c):
        raise RuntimeError("boom")

    fake.create_customer = boom
    assert _adv(svc, user).status == S.kyc_error  # backs off instead of raising
    row = _row(db_session, user)
    assert row.lease_until is None
    assert row.last_error == "RuntimeError" and row.attempts == 1
    assert row.next_attempt_at is not None


def test_unexpected_exception_logs_type_only_never_pii(db_session, log_lines, caplog):
    user, fake, svc = _ready(db_session)

    async def boom(c):
        # A pydantic error echoes the offending input, e.g. an email.
        TypeAdapter(int).validate_python("leak.me@example.com")

    fake.create_customer = boom
    with caplog.at_level("DEBUG"):
        _adv(svc, user)
    row = _row(db_session, user)
    assert row.status == S.kyc_error and row.last_error == "ValidationError"
    blob = "\n".join(m for _, m in log_lines) + caplog.text + str(row.last_error)
    assert "leak.me@example.com" not in blob
    assert any("anchor_account_step_failed" in m and "ValidationError" in m for _, m in log_lines)


def test_gender_other_profile_uses_row_gender_end_to_end(db_session, dispatched):
    user = _user(db_session)
    user.gender = "prefer_not_to_say"
    db_session.commit()
    svc = AnchorAccountService(db_session, FakeAnchorClient())
    svc.ensure_row(user, address=ADDR, gender="female")
    assert _row(db_session, user).gender == "Female"
    assert _adv(svc, user).status == S.active


def _unverified(db, fake, user):
    cid = _row(db, user).customer_id
    fake._customers[cid] = Customer(id=cid, verification_status="unverified")


def _kyc_pending_row(db, user, *, hours_ago):
    row = _row(db, user)
    row.kyc_submitted_at = datetime.now(UTC) - timedelta(hours=hours_ago)
    db.commit()


def test_verify_submission_stamps_kyc_submitted_at(db_session):
    user, fake, svc = _ready(db_session)
    fake.set_kyc_outcome("pending")
    assert _adv(svc, user).status == S.kyc_pending
    assert _row(db_session, user).kyc_submitted_at is not None


def test_kyc_pending_unverified_within_24h_keeps_waiting(db_session):
    user, fake, svc = _ready(db_session)
    fake.set_kyc_outcome("pending")
    assert _adv(svc, user).status == S.kyc_pending
    _unverified(db_session, fake, user)
    _kyc_pending_row(db_session, user, hours_ago=23)
    assert _adv(svc, user).status == S.kyc_pending
    assert _row(db_session, user).last_error is None


def test_kyc_pending_unverified_over_24h_goes_to_kyc_error_then_resubmits(db_session):
    user, fake, svc = _ready(db_session)
    fake.set_kyc_outcome("pending")
    assert _adv(svc, user).status == S.kyc_pending
    _unverified(db_session, fake, user)
    _kyc_pending_row(db_session, user, hours_ago=25)
    assert _adv(svc, user).status == S.kyc_error
    row = _row(db_session, user)
    assert row.last_error == "verify_not_started" and row.attempts == 1
    # the backoff path resubmits the verification once Anchor is ready to take it
    fake.set_kyc_outcome("approved")
    _past(db_session, user)
    assert _adv(svc, user).status == S.active  # kyc_error + unverified -> resubmit -> approved
    assert _row(db_session, user).kyc_submitted_at is not None
    assert datetime.now(UTC) - _aware_utc(_row(db_session, user).kyc_submitted_at) < timedelta(
        minutes=5
    )


def _aware_utc(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _soft_delete(db, user_id, *, anonymise=False):
    u = db.query(User).filter(User.id == user_id).one()
    u.deleted_at = datetime.now(UTC)
    if anonymise:
        u.anonymized_at = datetime.now(UTC)
    db.commit()


def test_advance_does_not_write_identity_back_after_anonymisation(db_session):
    user, fake, svc = _ready(db_session)
    fake.number_after_polls(0)
    row = _row(db_session, user)
    # Put the row at number_pending with a real Anchor account, then anonymise
    # the user while the get_account_numbers call is in flight.
    asyncio.run(svc.advance(user.id))  # runs to active
    row = _row(db_session, user)
    dep = row.deposit_account_id
    row.status = S.number_pending
    row.account_number = row.account_name = row.bank_name = row.bank_code = None
    db_session.commit()
    original = fake.get_account_numbers

    async def hook(deposit_id):
        res = await original(deposit_id)
        _soft_delete(db_session, user.id, anonymise=True)
        return res

    fake.get_account_numbers = hook
    asyncio.run(svc.advance(user.id))
    row = _row(db_session, user)
    assert row.status == S.number_pending
    assert row.account_name is None and row.account_number is None
    assert row.lease_until is None and row.deposit_account_id == dep


def test_customer_created_during_anonymisation_is_recorded_for_the_freeze_job(db_session):
    user, fake, svc = _ready(db_session)
    original = fake.create_customer

    async def hook(c):
        res = await original(c)
        _soft_delete(db_session, user.id, anonymise=True)
        return res

    fake.create_customer = hook
    asyncio.run(svc.advance(user.id))
    row = _row(db_session, user)
    assert row.customer_id == next(iter(fake._customers))  # opaque id kept, no PII
    assert row.status == S.customer_pending and row.first_name is None


def test_precheck_uses_kyc_phone_when_set(db_session):
    user, fake, svc = _ready(db_session, phone="+2348031234567")
    row = _row(db_session, user)
    row.bvn_phone_ciphertext = encrypt_pii("08099998888")
    row.kyc_phone = "08099998888"
    # customer already exists (as after the Task 6 phone hand-off)
    cust = asyncio.run(
        fake.create_customer(
            CustomerInput(
                first_name="Ada",
                last_name="Obi",
                email=user.email,
                phone_local="08099998888",
                address_line1="12 Marina Road",
                city="Ikeja",
                state="Lagos",
                user_ref=str(user.id),
            )
        )
    )
    row.customer_id = cust.id
    row.status = S.customer_pending
    db_session.commit()
    assert _adv(svc, user).status == S.active


@pytest.mark.parametrize(
    "raw", ["+2348031234567", "2348031234567", "+23408031234567", "23408031234567", "08031234567"]
)
def test_normalize_phone_forms(raw):
    from app.services.anchor_account_service import normalize_phone

    assert normalize_phone(raw) == "08031234567"


def test_create_customer_uses_kyc_phone_over_login_phone(db_session):
    user, fake, svc = _ready(db_session)
    row = _row(db_session, user)
    row.kyc_phone = "08031234567"  # set by phone re-verify before any customer exists
    row.bvn_phone_ciphertext = encrypt_pii("08031234567")
    db_session.commit()
    acct = _adv(svc, user)
    assert acct.status != S.phone_reverify
    (inp,) = fake._customer_inputs.values()
    assert inp.phone_local == "08031234567"


# ── L5 BVN re-entry: an Anchor rejection releases the typed BVN ───────────
def _l5(db, user, source="l5"):
    row = _row(db, user)
    row.bvn_source = source
    user.bvn_bidx = blind_index(BVN)
    db.commit()


def test_l5_kyc_rejection_clears_user_bvn(db_session):
    user, fake, svc = _ready(db_session)
    _l5(db_session, user)
    fake.set_kyc_outcome("rejected_other")
    assert _adv(svc, user).status == S.kyc_rejected
    db_session.refresh(user)
    assert user.bvn_ciphertext is None and user.bvn_bidx is None


def test_l5_bvn_in_use_clears_user_bvn(db_session):
    user, fake, svc = _ready(db_session)
    _l5(db_session, user)
    fake.bvn_registry[BVN] = "someone-else"
    assert _adv(svc, user).status == S.kyc_rejected
    assert _row(db_session, user).rejection_reason == "bvn_in_use"
    db_session.refresh(user)
    assert user.bvn_ciphertext is None and user.bvn_bidx is None


def test_l5_phone_reverify_does_not_clear_bvn(db_session):
    user, fake, svc = _ready(db_session)
    _l5(db_session, user)
    fake.set_kyc_outcome("rejected_phone")
    assert _adv(svc, user).status == S.phone_reverify
    db_session.refresh(user)
    assert user.bvn_ciphertext is not None and user.bvn_bidx is not None


def test_phase2_rejection_does_not_clear_bvn(db_session):
    user, fake, svc = _ready(db_session)
    _l5(db_session, user, source=None)
    fake.set_kyc_outcome("rejected_other")
    assert _adv(svc, user).status == S.kyc_rejected
    db_session.refresh(user)
    assert user.bvn_ciphertext is not None and user.bvn_bidx is not None
