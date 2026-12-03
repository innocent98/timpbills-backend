"""scripts/apply_anchor_book_transfer.py: dry run by default, Master-only, idempotent."""

from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.config import settings
from app.db.models._enums import TransactionType, WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.models.wallet_credit_key import WalletCreditKey
from app.integrations.anchor.fake import FakeAnchorClient
from scripts import apply_anchor_book_transfer as script

DEP = "dep-acct-0001"
MASTER = "master-acct-0001"
PROBE = "probe-deposit-0009"


@pytest.fixture(autouse=True)
def _quiet_push(monkeypatch):
    from app.services import anchor_money_service

    monkeypatch.setattr(anchor_money_service, "dispatch_money_received", lambda r: None)
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)


@pytest.fixture
def env(db_session, fake_redis):
    db = db_session
    user = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Obi",
        password_hash="x",
        kyc_level=KycLevel.tier_1,
    )
    db.add(user)
    db.commit()
    db.add(
        AnchorAccount(
            user_id=user.id,
            status=AnchorAccountStatus.active,
            deposit_account_id=DEP,
            account_number="5500000001",
        )
    )
    db.add(
        Wallet(
            user_id=user.id,
            balance=Decimal("0.00"),
            balance_cap=Decimal("300000.00"),
            provider=WalletProvider.anchor,
        )
    )
    db.commit()
    fake = FakeAnchorClient()
    fake.add_org_account(MASTER, "MASTER")
    for acct in (MASTER, PROBE, DEP):
        fake.set_balance(acct, 10_000_000)
    return type("Env", (), {"db": db, "user": user, "fake": fake, "redis": fake_redis})


async def _transfer(env, src, dst=DEP, ref="dash-1", kobo=50_000):
    return await env.fake.create_book_transfer(
        source_account_id=src,
        destination_account_id=dst,
        amount_kobo=kobo,
        reference=ref,
        reason="x",
    )


async def _run(env, transfer_id, *, apply):
    lines: list[str] = []
    code = await script.run(env.db, env.fake, env.redis, transfer_id, apply=apply, out=lines.append)
    return code, "\n".join(lines)


def _bal(env):
    env.db.expire_all()
    return env.db.query(Wallet).filter_by(user_id=env.user.id).one().balance


async def test_script_dry_run_writes_nothing(env):
    t = await _transfer(env, MASTER)
    code, out = await _run(env, t.id, apply=False)
    assert code == 0
    assert "direction: master_to_user" in out
    assert "amount_kobo: 50000" in out
    assert "matched_outbox_row: no" in out
    assert "credit the user's wallet" in out and "dry run" in out
    assert _bal(env) == Decimal("0.00")
    assert env.db.query(Transaction).count() == 0
    assert env.db.query(WalletCreditKey).count() == 0
    assert DEP not in out  # ids are shortened


async def test_script_apply_once_then_already_applied(env):
    t = await _transfer(env, MASTER)
    code, out = await _run(env, t.id, apply=True)
    assert code == 0 and "applied: completed" in out
    assert _bal(env) == Decimal("500.00")
    tx = env.db.query(Transaction).one()
    assert tx.type == TransactionType.wallet_funding
    assert tx.meta["funding_channel"] == "anchor_book"
    code, out = await _run(env, t.id, apply=True)
    assert code == 0 and "already applied" in out
    assert _bal(env) == Decimal("500.00")
    assert env.db.query(WalletCreditKey).filter_by(key=f"anchor_bk:{t.id}").count() == 1


async def test_script_refuses_non_master_source(env):
    """The probe deposit account that paid test user 1 is not our Master."""
    t = await _transfer(env, PROBE, ref="probe-1")
    for apply in (False, True):
        code, out = await _run(env, t.id, apply=apply)
        assert code == script.EXIT_REFUSED
        assert "REFUSED: source is not our Master account" in out
    assert _bal(env) == Decimal("0.00")
    assert env.db.query(WalletCreditKey).count() == 0


async def test_script_refuses_unknown_destination_and_pending(env):
    t = await _transfer(env, MASTER, dst=PROBE, ref="to-probe")
    code, out = await _run(env, t.id, apply=True)
    assert code == script.EXIT_REFUSED and "not an Anchor account of ours" in out
    from app.integrations.anchor.schemas import TransferResult

    p = TransferResult(
        id="p-anc_trsf",
        reference="p",
        status="PENDING",
        amount_kobo=1,
        kind="BOOK",
        source_account_id=MASTER,
        destination_account_id=DEP,
    )
    env.fake._transfers_by_id[p.id] = p
    code, out = await _run(env, p.id, apply=True)
    assert code == script.EXIT_REFUSED and "not COMPLETED" in out
    assert _bal(env) == Decimal("0.00")


async def test_script_refuses_inactive_destination(env):
    env.db.query(AnchorAccount).update({"status": AnchorAccountStatus.account_pending})
    env.db.commit()
    t = await _transfer(env, MASTER)
    code, out = await _run(env, t.id, apply=True)
    assert code == script.EXIT_REFUSED and "not active" in out
    assert _bal(env) == Decimal("0.00")


async def test_script_unknown_transfer(env):
    code, out = await _run(env, "nope-anc_trsf", apply=True)
    assert code == script.EXIT_NOT_FOUND and "not found" in out


async def test_script_apply_never_touches_a_matched_outbox_row(env):
    from app.db.models._enums import BookDirection, BookPurpose, BookStatus
    from app.db.models.anchor_book_transfer import AnchorBookTransfer

    svc_tx = env.db  # a credit row whose Anchor transfer already exists
    from app.services.transaction_service import TransactionService

    ts = TransactionService(db=svc_tx)
    tx = ts.create(user_id=env.user.id, type=TransactionType.refund, amount=Decimal("500.00"))
    row = AnchorBookTransfer(
        user_id=env.user.id,
        transaction_id=tx.id,
        direction=BookDirection.credit,
        purpose=BookPurpose.refund,
        status=BookStatus.queued,
        amount_kobo=50_000,
        base_reference="row-base-c",
        last_attempt=0,
    )
    env.db.add(row)
    env.db.commit()
    t = await _transfer(env, MASTER, ref="row-base-c-a1")
    for apply in (False, True):
        code, out = await _run(env, t.id, apply=apply)
        assert code == script.EXIT_MATCHED_ROW
        assert "matched_outbox_row: yes" in out and "nothing written here" in out
    assert _bal(env) == Decimal("0.00")
    env.db.expire_all()
    assert env.db.get(AnchorBookTransfer, row.id).status == BookStatus.queued


async def test_script_apply_exits_nonzero_on_an_unapplied_outcome(env, monkeypatch):
    from app.services.anchor_money_service import SettleOutcome

    async def _pending(*a, **k):
        return SettleOutcome.pending

    monkeypatch.setattr(script, "apply_planned", _pending)
    t = await _transfer(env, MASTER)
    code, out = await _run(env, t.id, apply=True)
    assert code == script.EXIT_NOT_APPLIED and "applied: pending" in out
