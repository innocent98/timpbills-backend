"""scripts/migrate_wallets_to_anchor.py: dry run by default, counts only, resumable."""

import itertools
import re
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.config import settings
from app.db.models._enums import MigrationStatus, TransactionType, WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.anchor_wallet_migration import AnchorWalletMigration
from app.db.models.app_setting import AppSetting
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.integrations.anchor.fake import FakeAnchorClient
from app.services.transaction_service import TransactionService
from scripts import migrate_wallets_to_anchor as script

_numbers = itertools.count(1)

MASTER = "master-acct-0001"


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    from app.workers.tasks import anchor_tasks

    sent: list[str] = []
    monkeypatch.setattr(
        anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: sent.append(rid)
    )
    return sent


def _user(db, *, balance, active=True, name="Ada Obi"):
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name=name,
        password_hash="x",
        kyc_level=KycLevel.tier_3,
    )
    db.add(u)
    db.commit()
    db.add(
        AnchorAccount(
            user_id=u.id,
            status=AnchorAccountStatus.active if active else AnchorAccountStatus.kyc_pending,
            deposit_account_id=f"dep-{uuid4().hex[:8]}",
            account_number=f"55{next(_numbers):08d}",  # placeholders, unique per user
        )
    )
    db.add(
        Wallet(
            user_id=u.id,
            balance=Decimal(balance),
            balance_cap=Decimal("9999999"),
            provider=WalletProvider.paystack,
        )
    )
    db.commit()
    return u


@pytest.fixture
def env(db_session, fake_redis):
    fake = FakeAnchorClient()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(MASTER, 100_000_000)  # 1,000,000 naira
    lines: list[str] = []
    return SimpleNamespace(db=db_session, redis=fake_redis, fake=fake, lines=lines)


async def _run(env, **kw):
    code = await script.run(
        env.db, env.fake, env.redis, out=env.lines.append, **{"apply": False, **kw}
    )
    return code, dict(ln.split("=", 1) for ln in env.lines if "=" in ln)


def _providers(env):
    env.db.expire_all()
    return {w.provider for w in env.db.query(Wallet).all()}


async def test_dry_run_writes_nothing_prints_counts_only(env, _enabled):
    _user(env.db, balance="1500.00")
    _user(env.db, balance="0.00")
    _user(env.db, balance="10.00", active=False)
    inflight = _user(env.db, balance="20.00")
    TransactionService(db=env.db).create(
        user_id=inflight.id, type=TransactionType.airtime, amount=Decimal("5.00")
    )
    code, out = await _run(env)
    assert code == 0 and env.lines[0] == "DRY RUN"
    assert out["eligible"] == "2" and out["zero_balance"] == "1"
    assert out["skipped_in_flight"] == "1" and out["skipped_not_active"] == "1"
    assert out["already_done"] == "0"
    assert out["batch_total_kobo"] == "150000" and out["master_needed_kobo"] == "150000"
    assert out["master_available_kobo"] == "100000000"
    assert _providers(env) == {WalletProvider.paystack}
    assert env.db.query(AnchorWalletMigration).count() == 0
    assert env.db.query(AnchorBookTransfer).count() == 0 and _enabled == []


async def test_apply_moves_and_rerun_is_idempotent(env, _enabled):
    _user(env.db, balance="1500.00")
    _user(env.db, balance="0.00")
    code, out = await _run(env, apply=True)
    assert code == 0 and out["result_staged"] == "1" and out["result_completed_zero"] == "1"
    assert _providers(env) == {WalletProvider.anchor}
    assert env.db.query(AnchorWalletMigration).count() == 2
    assert len(_enabled) == 1
    env.lines.clear()
    code, out = await _run(env, apply=True)
    assert code == 0 and out["eligible"] == "0" and out["already_done"] == "2"
    assert env.db.query(AnchorBookTransfer).count() == 1 and len(_enabled) == 1


async def test_apply_refuses_when_master_below_total_plus_floor(env, _enabled):
    _user(env.db, balance="1500.00")
    env.fake.set_balance(MASTER, 150_000 + 5_000_000 - 1)  # one kobo short of total + floor
    code, out = await _run(env, apply=True)
    assert code == script.EXIT_REFUSED
    assert any(ln.startswith("REFUSED") for ln in env.lines)
    assert _providers(env) == {WalletProvider.paystack} and _enabled == []
    # exactly enough passes
    env.lines.clear()
    env.fake.set_balance(MASTER, 150_000 + 5_000_000)
    code, _ = await _run(env, apply=True)
    assert code == 0 and _providers(env) == {WalletProvider.anchor}


async def test_floor_setting_is_read(env):
    _user(env.db, balance="1500.00")
    env.db.add(AppSetting(key=script.FLOOR_SETTING, value="99999999"))
    env.db.commit()
    code, out = await _run(env, apply=True)
    assert code == script.EXIT_REFUSED and out["master_floor_kobo"] == "99999999"


async def test_refuses_when_staged_outstanding_not_covered(env):
    u = _user(env.db, balance="1000.00")
    env.db.add(
        AnchorWalletMigration(
            user_id=_user(env.db, balance="0.00").id,
            amount_kobo=90_000_000,
            status=MigrationStatus.staged,
        )
    )
    env.db.commit()
    env.fake.set_balance(MASTER, 95_099_999)  # 90M staged + 100k + 5M floor, one kobo short
    code, out = await _run(env, apply=True)
    assert code == script.EXIT_REFUSED and out["staged_outstanding_kobo"] == "90000000"
    assert u is not None


async def test_apply_refused_when_anchor_disabled(env, monkeypatch):
    _user(env.db, balance="1500.00")
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)
    code, _ = await _run(env, apply=True)
    assert code == script.EXIT_REFUSED


async def test_batch_limit_and_resume(env, _enabled):
    for _ in range(5):
        _user(env.db, balance="100.00")
    code, out = await _run(env, apply=True, batch=2)
    assert out["eligible"] == "5" and out["batch_users"] == "2" and out["result_staged"] == "2"
    assert env.db.query(AnchorWalletMigration).count() == 2
    env.lines.clear()
    _, out = await _run(env, apply=True, batch=2)
    assert out["eligible"] == "3" and out["already_done"] == "2" and out["result_staged"] == "2"
    env.lines.clear()
    _, out = await _run(env, apply=True, batch=2)
    assert out["eligible"] == "1" and out["result_staged"] == "1"
    assert env.db.query(AnchorWalletMigration).count() == 5 and len(_enabled) == 5


async def test_max_total_kobo_caps_the_batch(env):
    _user(env.db, balance="100.00")
    _user(env.db, balance="100.00")
    _user(env.db, balance="5000.00")
    _, out = await _run(env, max_total_kobo=25_000)
    assert out["batch_users"] == "2" and out["batch_total_kobo"] == "20000"
    assert out["over_max_total_users"] == "1"


async def test_user_id_filter_restricts_to_one_user(env):
    a = _user(env.db, balance="100.00")
    _user(env.db, balance="200.00")
    _, out = await _run(env, apply=True, user_id=a.id)
    assert out["result_staged"] == "1"
    env.db.expire_all()
    done = env.db.query(AnchorWalletMigration).one()
    assert done.user_id == a.id


async def test_output_has_no_ids_or_names(env):
    u = _user(env.db, balance="1500.00", name="Zanzibar Quixote")
    await _run(env)
    await _run(env, apply=True)
    text = "\n".join(env.lines)
    assert "Zanzibar" not in text and "Quixote" not in text
    assert str(u.id) not in text and str(u.id)[:8] not in text
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", text)
    assert "@" not in text and "5500000001" not in text and "+234" not in text
    for line in env.lines:
        assert re.fullmatch(r"[A-Z ]+|[a-z_]+=[0-9a-z]+|REFUSED.*", line), line


async def test_dry_run_totals_subtract_applied_inbound(env, _enabled):
    from app.db.models._enums import TransactionStatus
    from app.db.models.payment import Payment

    user = _user(env.db, balance="1500.00")
    tx = TransactionService(db=env.db).create(
        user_id=user.id, type=TransactionType.wallet_funding, amount=Decimal("500.00")
    )
    TransactionService(db=env.db).transition(tx, to_status=TransactionStatus.success, reason="t")
    env.db.add(
        Payment(
            transaction_id=tx.id,
            provider="anchor",
            provider_reference="anchor:inb-1",
            status="success",
        )
    )
    env.db.commit()
    _code, out = await _run(env)
    assert out["eligible_total_kobo"] == "100000"  # 1,500 mirror minus 500 already in Anchor


async def test_needs_ops_user_is_skipped_and_counted(env, _enabled):
    parked = _user(env.db, balance="900.00")
    _user(env.db, balance="0.00")
    env.db.add(
        AnchorWalletMigration(
            user_id=parked.id,
            amount_kobo=0,
            status=MigrationStatus.needs_ops,
            attempts=12,
        )
    )
    env.db.commit()
    code, out = await _run(env, apply=True)
    assert code == 0 and out["needs_ops"] == "1" and out["eligible"] == "1"
    env.db.expire_all()
    w = env.db.query(Wallet).filter_by(user_id=parked.id).one()
    assert w.provider == WalletProvider.paystack
    assert env.db.query(AnchorBookTransfer).count() == 0 and _enabled == []
