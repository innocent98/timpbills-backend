"""Account deletion x Anchor: freeze the deposit account, keep encrypted
BVN/NIN for 5 years (CBN AML), scrub other PII, purge on schedule."""

import itertools
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import User
from app.db.models.wallet import Wallet


class _StubAnchor:
    def __init__(self, fail: bool = False, listed: tuple[str, ...] = ()) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail = fail
        self.listed = listed
        self.list_calls: list[str] = []

    async def list_customer_deposit_accounts(self, customer_id: str):
        self.list_calls.append(customer_id)
        if self.fail:
            raise RuntimeError("anchor down")
        return [type("Dep", (), {"id": i})() for i in self.listed]

    async def freeze_account(self, deposit_account_id: str, reason: str) -> None:
        self.calls.append((deposit_account_id, reason))
        if self.fail:
            raise RuntimeError("anchor down")


_numbers = itertools.count(1)

def _user(
    db, *, days_ago=31, bvn=True, deposit="auto", status=AnchorAccountStatus.active, customer=True
):
    tag = uuid.uuid4().hex[:8]
    if deposit == "auto":
        deposit = f"dep-{tag}"
    u = User(
        id=uuid.uuid4(),
        email=f"{tag}@e.co",
        phone=f"+23481{tag[:8]}"[:14],
        full_name="Real Name",
        password_hash="x",
        is_active=False,
        referral_code=tag[:8],
        deleted_at=datetime.now(UTC) - timedelta(days=days_ago),
        bvn_ciphertext="enc-bvn" if bvn else None,
        bvn_bidx=f"bvn-{tag}" if bvn else None,
        nin_ciphertext="enc-nin" if bvn else None,
        nin_bidx=f"nin-{tag}" if bvn else None,
    )
    db.add(u)
    db.flush()
    db.add(
        Wallet(
            id=uuid.uuid4(), user_id=u.id, balance=Decimal("0.00"), balance_cap=Decimal("50000.00")
        )
    )
    db.add(
        AnchorAccount(
            user_id=u.id,
            status=status,
            customer_id=f"cust-{tag}" if customer else None,
            deposit_account_id=deposit,
            account_number=f"01{next(_numbers):08d}",  # placeholders, unique per user
            account_name="REAL NAME",
            bank_name="Anchor MFB",
            bank_code="999",
            first_name="Real",
            last_name="Name",
            middle_name="M",
            gender="Male",
            address_line1="12 Marina Road",
            city="Ikeja",
            state="Lagos",
            postal_code="100001",
            kyc_phone="08012345678",
            bvn_phone_ciphertext="enc-phone",
            bvn_phone_masked="0801***5678",
        )
    )
    db.commit()
    return u


def _run(db, fn_name, stub=None, enabled=True, monkeypatch=None):
    from app.workers.tasks import account_tasks as at

    stub = stub or _StubAnchor()
    orig = db.close
    db.close = lambda: None
    try:
        with (
            patch.object(at, "SessionLocal", lambda: db),
            patch("app.integrations.anchor.factory.select_anchor_client", lambda: stub),
            patch.object(settings, "ANCHOR_ENABLED", enabled),
        ):
            return getattr(at, fn_name)()
    finally:
        db.close = orig


def _acct(db, uid):
    db.expire_all()
    return db.query(AnchorAccount).filter(AnchorAccount.user_id == uid).one()


def test_anonymise_keeps_ciphertext_and_sets_purge_date(db_session):
    u = _user(db_session)
    _run(db_session, "anonymize_deleted_accounts")
    db_session.expire_all()
    fresh = db_session.query(User).filter(User.id == u.id).one()
    assert fresh.anonymized_at is not None
    assert fresh.bvn_ciphertext == "enc-bvn" and fresh.nin_ciphertext == "enc-nin"
    assert fresh.bvn_bidx and fresh.nin_bidx
    purge = fresh.pii_purge_after
    if purge.tzinfo is None:
        purge = purge.replace(tzinfo=UTC)
    anon = fresh.anonymized_at
    if anon.tzinfo is None:
        anon = anon.replace(tzinfo=UTC)
    assert timedelta(days=1825) <= purge - anon <= timedelta(days=1827)


def test_freeze_called_once_and_status_frozen(db_session):
    u = _user(db_session)
    stub = _StubAnchor()
    _run(db_session, "anonymize_deleted_accounts", stub)
    assert stub.calls == [(u.anchor_account.deposit_account_id, "account_closed")]
    assert _acct(db_session, u.id).status == AnchorAccountStatus.frozen
    _run(db_session, "anonymize_deleted_accounts", stub)
    assert len(stub.calls) == 1


def test_freeze_failure_does_not_block_and_leaves_status(db_session):
    u = _user(db_session)
    stub = _StubAnchor(fail=True)
    result = _run(db_session, "anonymize_deleted_accounts", stub)
    assert result["anonymized"] == 1
    db_session.expire_all()
    assert db_session.query(User).filter(User.id == u.id).one().anonymized_at is not None
    assert _acct(db_session, u.id).status == AnchorAccountStatus.active


def test_failed_freeze_is_retried_on_next_run(db_session):
    u = _user(db_session)
    _run(db_session, "anonymize_deleted_accounts", _StubAnchor(fail=True))
    ok = _StubAnchor()
    _run(db_session, "anonymize_deleted_accounts", ok)
    assert ok.calls == [(_acct(db_session, u.id).deposit_account_id, "account_closed")]
    assert _acct(db_session, u.id).status == AnchorAccountStatus.frozen


def test_no_freeze_when_flag_off_or_no_deposit_account(db_session):
    off = _user(db_session)
    dep_off = off.anchor_account.deposit_account_id
    stub = _StubAnchor()
    _run(db_session, "anonymize_deleted_accounts", stub, enabled=False)
    assert stub.calls == []
    assert _acct(db_session, off.id).status == AnchorAccountStatus.active
    nodep = _user(
        db_session, deposit=None, customer=False, status=AnchorAccountStatus.awaiting_bvn
    )
    _run(db_session, "anonymize_deleted_accounts", stub, enabled=True)
    # flag-off user is retried now the flag is on; the no-deposit user is never frozen
    assert [c[0] for c in stub.calls] == [dep_off]
    assert _acct(db_session, nodep.id).status == AnchorAccountStatus.frozen


@pytest.mark.parametrize(
    "field",
    [
        "address_line1",
        "city",
        "state",
        "postal_code",
        "kyc_phone",
        "bvn_phone_masked",
        "account_name",
        "first_name",
        "last_name",
        "middle_name",
        "gender",
    ],
)
def test_pii_field_nulled_on_anchor_row(db_session, field):
    u = _user(db_session)
    _run(db_session, "anonymize_deleted_accounts")
    assert getattr(_acct(db_session, u.id), field) is None


def test_non_pii_anchor_fields_kept(db_session):
    u = _user(db_session)
    number = _acct(db_session, u.id).account_number
    _run(db_session, "anonymize_deleted_accounts")
    a = _acct(db_session, u.id)
    assert a.customer_id and a.deposit_account_id.startswith("dep-")
    assert a.account_number == number and a.bank_name == "Anchor MFB"
    assert a.bank_code == "999"
    assert a.bvn_phone_ciphertext == "enc-phone"


def test_purge_clears_only_expired_rows(db_session):
    now = datetime.now(UTC)
    expired = _user(db_session)
    live = _user(db_session)
    for u, when in ((expired, now - timedelta(days=1)), (live, now + timedelta(days=100))):
        u.pii_purge_after = when
        u.anonymized_at = now - timedelta(days=5)
    db_session.commit()
    result = _run(db_session, "purge_expired_pii")
    assert result["purged"] == 1
    db_session.expire_all()
    e = db_session.query(User).filter(User.id == expired.id).one()
    assert e.bvn_ciphertext is None and e.bvn_bidx is None
    assert e.nin_ciphertext is None and e.nin_bidx is None
    assert _acct(db_session, expired.id).bvn_phone_ciphertext is None
    lv = db_session.query(User).filter(User.id == live.id).one()
    assert lv.bvn_ciphertext == "enc-bvn" and lv.nin_bidx
    assert _acct(db_session, live.id).bvn_phone_ciphertext == "enc-phone"


def test_inflight_row_without_deposit_is_frozen_and_rejection_cleared(db_session):
    u = _user(db_session, deposit=None, customer=False, status=AnchorAccountStatus.kyc_pending)
    a = _acct(db_session, u.id)
    a.rejection_reason = "bvn mismatch"
    db_session.commit()
    _run(db_session, "anonymize_deleted_accounts")
    a = _acct(db_session, u.id)
    assert a.status == AnchorAccountStatus.frozen
    assert a.last_error == "account_closed"
    assert a.rejection_reason is None


async def test_sweep_skips_anonymised_inflight_row(db_session):
    from contextlib import contextmanager

    from app.workers.tasks.anchor_tasks import sweep_anchor_accounts_impl

    u = _user(db_session, deposit=None, customer=False, status=AnchorAccountStatus.kyc_pending)
    a = _acct(db_session, u.id)
    a.updated_at = datetime.now(UTC) - timedelta(seconds=300)
    db_session.commit()
    _run(db_session, "anonymize_deleted_accounts")
    seen = []

    class Rec:
        async def advance(self, uid):
            seen.append(uid)

    @contextmanager
    def scope():
        yield db_session

    await sweep_anchor_accounts_impl(db_session, scope, lambda s: Rec())
    assert seen == []


async def test_advance_noop_for_deleted_user(db_session):
    from app.services.anchor_account_service import AnchorAccountService

    class Boom:
        def __getattr__(self, name):
            raise AssertionError(f"anchor called: {name}")

    u = _user(db_session, deposit=None, status=AnchorAccountStatus.customer_pending)
    acct = await AnchorAccountService(db_session, Boom()).advance(u.id)
    assert acct.status == AnchorAccountStatus.customer_pending


def test_orphan_customer_without_stored_account_is_looked_up_and_frozen(db_session):
    u = _user(db_session, deposit=None, status=AnchorAccountStatus.account_pending)
    stub = _StubAnchor(listed=("dep-late-1", "dep-late-2"))
    _run(db_session, "anonymize_deleted_accounts", stub)
    assert stub.list_calls == [_acct(db_session, u.id).customer_id]
    assert stub.calls == [("dep-late-1", "account_closed"), ("dep-late-2", "account_closed")]
    a = _acct(db_session, u.id)
    assert a.status == AnchorAccountStatus.frozen
    assert a.deposit_account_id == "dep-late-1"


def test_orphan_customer_is_not_closed_locally_before_lookup_succeeds(db_session):
    u = _user(db_session, deposit=None, status=AnchorAccountStatus.account_pending)
    stub = _StubAnchor(fail=True)
    _run(db_session, "anonymize_deleted_accounts", stub)
    a = _acct(db_session, u.id)
    assert a.status == AnchorAccountStatus.account_pending  # retried later, not closed
    ok = _StubAnchor(listed=("dep-late",))
    _run(db_session, "anonymize_deleted_accounts", ok)
    assert ok.calls == [("dep-late", "account_closed")]
    assert _acct(db_session, u.id).status == AnchorAccountStatus.frozen


def test_orphan_customer_with_no_account_at_anchor_is_frozen(db_session):
    u = _user(db_session, deposit=None, status=AnchorAccountStatus.kyc_pending)
    stub = _StubAnchor(listed=())
    _run(db_session, "anonymize_deleted_accounts", stub)
    assert stub.calls == []
    a = _acct(db_session, u.id)
    assert a.status == AnchorAccountStatus.frozen and a.deposit_account_id is None


def test_freeze_failure_log_has_no_traceback_or_body(db_session, caplog):
    from loguru import logger

    records: list[str] = []
    sink = logger.add(lambda m: records.append(str(m)), level="DEBUG")
    try:
        _user(db_session)
        _run(db_session, "anonymize_deleted_accounts", _StubAnchor(fail=True))
    finally:
        logger.remove(sink)
    text = "\n".join(records)
    assert "anchor_freeze_failed" in text and "RuntimeError" in text
    assert "Traceback" not in text and "anchor down" not in text
