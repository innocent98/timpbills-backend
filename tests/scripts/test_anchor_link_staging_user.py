"""scripts/anchor_link_staging_user.py: staging only, dry run by default, idempotent."""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from app.db.models._enums import WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.integrations.anchor.schemas import AccountNumber, DepositAccount
from scripts import anchor_link_staging_user as script

CUST = "cust-probe-b-0001"
DEP = "dep-probe-b-0001"


class StubAnchor:
    """Read-only stand-in: one customer owning one deposit account."""

    async def list_customer_deposit_accounts(self, customer_id):
        if customer_id != CUST:
            return []
        return [DepositAccount(id=DEP, account_name="Probe B", status="ACTIVE")]

    async def get_account_numbers(self, deposit_account_id):
        return [
            AccountNumber(
                account_number="5500000009",
                account_name="Probe B",
                bank_name="PROVIDUS BANK",
                bank_code="000023",
                status="ACTIVE",
            )
        ]


def _user(db, **kw):
    user = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Test User",
        password_hash="x",
        kyc_level=KycLevel.tier_1,
        **kw,
    )
    db.add(user)
    db.commit()
    db.add(Wallet(user_id=user.id, balance=Decimal("0.00"), balance_cap=Decimal("300000.00")))
    db.commit()
    return user


@pytest.fixture
def user(db_session):
    return _user(db_session)


async def _run(db, user, *, env="staging", apply=False, verify=True, dep=DEP, cust=CUST):
    lines: list[str] = []
    code = await script.run(
        db,
        StubAnchor(),
        environment=env,
        user_id=user.id,
        customer_id=cust,
        deposit_account_id=dep,
        apply=apply,
        verify=verify,
        out=lines.append,
    )
    return code, "\n".join(lines)


def _provider(db, user):
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).one().provider


async def test_dry_run_writes_nothing(db_session, user):
    code, out = await _run(db_session, user)
    assert code == 0 and "dry run" in out and "anchor_row: none" in out
    assert db_session.query(AnchorAccount).count() == 0
    assert _provider(db_session, user) == WalletProvider.paystack
    assert "5500000009" not in out and DEP not in out


async def test_apply_links_user(db_session, user):
    code, out = await _run(db_session, user, apply=True)
    assert code == 0 and "applied" in out
    assert "5500000009" not in out and "Probe" not in out
    row = db_session.query(AnchorAccount).filter_by(user_id=user.id).one()
    assert row.status == AnchorAccountStatus.active
    assert (row.customer_id, row.deposit_account_id) == (CUST, DEP)
    assert row.account_number == "5500000009" and row.bank_code == "000023"
    assert _provider(db_session, user) == WalletProvider.anchor


async def test_apply_updates_existing_pending_row(db_session, user):
    db_session.add(AnchorAccount(user_id=user.id, status=AnchorAccountStatus.kyc_error))
    db_session.commit()
    code, _ = await _run(db_session, user, apply=True)
    assert code == 0
    row = db_session.query(AnchorAccount).filter_by(user_id=user.id).one()
    assert row.status == AnchorAccountStatus.active and row.deposit_account_id == DEP


async def test_apply_requires_verify(db_session, user):
    code, out = await _run(db_session, user, apply=True, verify=False)
    assert code == 2 and "--verify" in out
    assert db_session.query(AnchorAccount).count() == 0


@pytest.mark.parametrize("env", ["production", "prod", ""])
async def test_refuses_production(db_session, user, env):
    code, out = await _run(db_session, user, env=env, apply=True)
    assert code == 2 and "REFUSED" in out
    assert db_session.query(AnchorAccount).count() == 0
    assert _provider(db_session, user) == WalletProvider.paystack


async def test_refuses_deposit_account_linked_to_other_user(db_session, user):
    other = _user(db_session)
    db_session.add(
        AnchorAccount(
            user_id=other.id,
            status=AnchorAccountStatus.active,
            customer_id="cust-other",
            deposit_account_id=DEP,
        )
    )
    db_session.commit()
    code, out = await _run(db_session, user, apply=True)
    assert code == 2 and "already linked to another user" in out
    assert db_session.query(AnchorAccount).filter_by(user_id=user.id).count() == 0
    assert _provider(db_session, user) == WalletProvider.paystack


async def test_refuses_inactive_user(db_session):
    user = _user(db_session, is_active=False)
    code, out = await _run(db_session, user, apply=True)
    assert code == 2 and "inactive or deleted" in out
    assert db_session.query(AnchorAccount).count() == 0


async def test_refuses_deleted_user(db_session):
    user = _user(db_session, deleted_at=datetime.now(UTC))
    code, _ = await _run(db_session, user, apply=True)
    assert code == 2


async def test_refuses_missing_wallet(db_session):
    user = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="No Wallet",
        password_hash="x",
        kyc_level=KycLevel.tier_1,
    )
    db_session.add(user)
    db_session.commit()
    code, out = await _run(db_session, user, apply=True)
    assert code == 2 and "no wallet" in out


async def test_refuses_active_row_for_different_account(db_session, user):
    db_session.add(
        AnchorAccount(
            user_id=user.id,
            status=AnchorAccountStatus.active,
            customer_id="cust-else",
            deposit_account_id="dep-else",
        )
    )
    db_session.commit()
    code, out = await _run(db_session, user, apply=True)
    assert code == 2 and "different account" in out
    row = db_session.query(AnchorAccount).filter_by(user_id=user.id).one()
    assert row.deposit_account_id == "dep-else"


async def test_anchor_check_fails_when_customer_does_not_own_account(db_session, user):
    code, out = await _run(db_session, user, apply=True, cust="cust-wrong")
    assert code == 3 and "does not belong" in out
    assert db_session.query(AnchorAccount).count() == 0


async def test_second_apply_is_a_noop(db_session, user):
    assert (await _run(db_session, user, apply=True))[0] == 0
    code, out = await _run(db_session, user, apply=True)
    assert code == 0 and "already linked" in out
    assert db_session.query(AnchorAccount).filter_by(user_id=user.id).count() == 1


async def test_refuses_when_anchor_base_url_is_not_sandbox(db_session, user, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "ANCHOR_BASE_URL", "https://api.getanchor.co")
    code, out = await _run(db_session, user, apply=True)
    assert code == 2 and "sandbox" in out
    assert db_session.query(AnchorAccount).count() == 0
    assert _provider(db_session, user) == WalletProvider.paystack
