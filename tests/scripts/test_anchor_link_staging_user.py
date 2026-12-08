"""scripts/anchor_link_staging_user.py: staging only, dry run by default, idempotent."""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from app.db.models._enums import WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.models.payment import Payment
from app.db.models.transaction import Transaction
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.anchor.schemas import AccountNumber, DepositAccount
from scripts import anchor_link_staging_user as script

CUST = "cust-probe-b-0001"
DEP = "dep-probe-b-0001"


class StubAnchor(FakeAnchorClient):
    """One customer owning one deposit account, with the fake's balances,
    inbound transfers and payments for the backfill step."""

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


async def _run(
    db, user, *, env="staging", apply=False, verify=True, dep=DEP, cust=CUST, anchor=None
):
    lines: list[str] = []
    code = await script.run(
        db,
        anchor or StubAnchor(),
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


# ── mirror backfill: the linked wallet must equal probe B's Anchor balance ──


def _wallet(db, user):
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).one()


def _funding(db, user):
    return db.query(Transaction).filter_by(user_id=user.id).order_by(Transaction.created_at).all()


async def test_dry_run_prints_backfill_plan_and_writes_nothing(db_session, user):
    anchor = StubAnchor()
    anchor.set_balance(DEP, 1_000_000)
    anchor.add_inbound(DEP, 250_000)  # NIP inflow the backstop would credit
    code, out = await _run(db_session, user, anchor=anchor)
    assert code == 0
    assert "anchor_available_kobo: 1250000" in out
    assert "backstop_estimate: 1 inbound, 250000 kobo" in out
    assert "backfill_estimate_kobo: 1000000" in out
    assert _wallet(db_session, user).balance == 0
    assert _funding(db_session, user) == []


async def test_apply_backfills_mirror_to_anchor_balance(db_session, user):
    anchor = StubAnchor()
    anchor.set_balance(DEP, 1_113_400)  # book transfers in: never credited by the backstop
    code, out = await _run(db_session, user, apply=True, anchor=anchor)
    assert code == 0 and "backfilled_kobo: 1113400" in out
    wallet = _wallet(db_session, user)
    assert wallet.balance == Decimal("11134.00")
    assert wallet.provider == WalletProvider.anchor
    [tx] = _funding(db_session, user)
    assert tx.amount == Decimal("11134.00")
    assert tx.meta["credit_source"] == "staging_link_backfill"
    assert tx.status.value == "success"


async def test_apply_lets_backstop_book_inflows_then_backfills_the_rest(db_session, user):
    anchor = StubAnchor()
    anchor.set_balance(DEP, 600_000)
    anchor.add_inbound(DEP, 400_000)  # balance now 1,000,000 kobo
    code, out = await _run(db_session, user, apply=True, anchor=anchor)
    assert code == 0
    assert "backstop_credited: yes" in out and "backfilled_kobo: 600000" in out
    assert _wallet(db_session, user).balance == Decimal("10000.00")
    sources = sorted(t.meta.get("credit_source") for t in _funding(db_session, user))
    assert sources == ["reconcile", "staging_link_backfill"]
    assert db_session.query(Payment).count() == 1  # only the real inflow has a payment row


async def test_apply_with_nothing_to_backfill_books_no_row(db_session, user):
    anchor = StubAnchor()
    anchor.add_inbound(DEP, 300_000)
    code, out = await _run(db_session, user, apply=True, anchor=anchor)
    assert code == 0 and "backfilled_kobo: 0" in out
    assert [t.meta.get("credit_source") for t in _funding(db_session, user)] == ["reconcile"]
    assert _wallet(db_session, user).provider == WalletProvider.anchor


async def test_apply_refuses_when_mirror_ends_above_anchor(db_session, user):
    anchor = StubAnchor()
    anchor.add_inbound(DEP, 300_000)
    anchor.set_balance(DEP, 100_000)  # money left B after the inflow: mirror would exceed Anchor
    code, out = await _run(db_session, user, apply=True, anchor=anchor)
    assert code == 2 and "above Anchor" in out
    # Linked but left on paystack, so no drift row and no money moves on it.
    assert _wallet(db_session, user).provider == WalletProvider.paystack


async def test_rerun_after_partial_apply_resumes(db_session, user):
    anchor = StubAnchor()
    anchor.set_balance(DEP, 500_000)
    anchor.add_inbound(DEP, 200_000)
    # A first run that linked and ran the backstop but stopped before the backfill.
    db_session.add(
        AnchorAccount(
            user_id=user.id,
            status=AnchorAccountStatus.active,
            customer_id=CUST,
            deposit_account_id=DEP,
        )
    )
    db_session.commit()
    wallet = _wallet(db_session, user)
    wallet.balance = Decimal("2000.00")
    db_session.commit()
    code, out = await _run(db_session, user, apply=True, anchor=anchor)
    assert code == 0 and "resuming" in out
    assert _wallet(db_session, user).provider == WalletProvider.anchor


# ── review fixes: missing wallet, in-flight row, unbooked inbound, race, key ──


async def test_user_without_wallet_gets_one_on_apply(db_session):
    user = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="No Wallet Yet",
        password_hash="x",
        kyc_level=KycLevel.tier_1,
    )
    db_session.add(user)
    db_session.commit()
    anchor = StubAnchor()
    anchor.set_balance(DEP, 500_000)
    code, out = await _run(db_session, user, anchor=anchor)
    assert code == 0 and "wallet: none (created by --apply)" in out
    assert db_session.query(Wallet).filter_by(user_id=user.id).count() == 0
    code, out = await _run(db_session, user, apply=True, anchor=anchor)
    assert code == 0 and "backfilled_kobo: 500000" in out
    wallet = _wallet(db_session, user)
    assert wallet.balance == Decimal("5000.00") and wallet.provider == WalletProvider.anchor


async def test_refuses_while_a_book_transfer_is_sending(db_session, user):
    from app.db.models._enums import (
        BookDirection,
        BookPurpose,
        BookStatus,
        TransactionStatus,
        TransactionType,
    )
    from app.db.models.anchor_book_transfer import AnchorBookTransfer

    tx = Transaction(
        user_id=user.id,
        reference=f"ref-{uuid4().hex[:12]}",
        type=TransactionType.airtime,
        status=TransactionStatus.processing,
        amount=Decimal("100.00"),
        fee=Decimal("0.00"),
    )
    db_session.add(tx)
    db_session.flush()
    db_session.add(
        AnchorBookTransfer(
            user_id=user.id,
            transaction_id=tx.id,
            direction=BookDirection.debit,
            purpose=BookPurpose.purchase,
            status=BookStatus.sending,
            amount_kobo=10_000,
            base_reference=f"bk-{uuid4().hex[:12]}",
        )
    )
    db_session.commit()
    code, out = await _run(db_session, user, apply=True)
    assert code == 2 and "in flight" in out
    assert db_session.query(AnchorAccount).count() == 0


async def test_unbooked_inbound_at_backfill_time_stops_on_paystack(db_session, user):
    anchor = StubAnchor()
    anchor.set_balance(DEP, 500_000)
    inbound_id = anchor.add_inbound(DEP, 100_000)
    # Too young for the backstop, already inside Anchor's available balance.
    young = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    anchor._inbound[inbound_id] = anchor._inbound[inbound_id].model_copy(
        update={"created_at": young}
    )
    code, out = await _run(db_session, user, apply=True, anchor=anchor)
    assert code == 3 and "not yet booked" in out
    wallet = _wallet(db_session, user)
    assert wallet.provider == WalletProvider.paystack and wallet.balance == 0


async def test_backstop_race_exits_for_a_rerun(db_session, user, monkeypatch):
    from app.services.anchor_inbound_service import InboundRaceLost
    from app.services.anchor_reconcile_service import AnchorReconcileService

    async def lost(self, user_id, deposit_id):
        raise InboundRaceLost("fake-inb")

    monkeypatch.setattr(AnchorReconcileService, "_backstop", lost)
    code, out = await _run(db_session, user, apply=True)
    assert code == 3 and "rerun" in out
    assert _wallet(db_session, user).provider == WalletProvider.paystack


async def test_backfill_credit_key_is_per_run(db_session, user):
    from app.db.models.wallet_credit_key import WalletCreditKey

    anchor = StubAnchor()
    anchor.set_balance(DEP, 200_000)
    assert (await _run(db_session, user, apply=True, anchor=anchor))[0] == 0
    [tx] = _funding(db_session, user)
    keys = [k.key for k in db_session.query(WalletCreditKey).all()]
    assert any(tx.reference in k for k in keys)
