"""L19: daily anchor_migration_summary (INFO) and paystack_liability_nonzero (ERROR)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    MigrationStatus,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.anchor_wallet_migration import AnchorWalletMigration
from app.db.models.app_setting import AppSetting
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services.anchor_migration_report import log_migration_summary

NOW = datetime(2027, 2, 1, 6, 0, tzinfo=UTC)


class _Logs:
    def __init__(self):
        self.lines: list[tuple[str, str]] = []

    def text(self, level=None):
        return "\n".join(m for lv, m in self.lines if level is None or lv == level)


@pytest.fixture
def logs():
    from loguru import logger

    cap = _Logs()
    hid = logger.add(lambda m: cap.lines.append((m.record["level"].name, str(m))), level="INFO")
    yield cap
    logger.remove(hid)


def _user(db, *, balance, provider=WalletProvider.paystack, bvn=False):
    u = User(
        email=f"{uuid4().hex[:8]}@private.example",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Private Person",
        password_hash="x",
        bvn_bidx=uuid4().hex if bvn else None,
    )
    db.add(u)
    db.commit()
    db.add(Wallet(user_id=u.id, balance=Decimal(balance), provider=provider))
    db.commit()
    return u


def _active_account(db, user, *, age_hours):
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus

    db.add(
        AnchorAccount(
            user_id=user.id,
            status=AnchorAccountStatus.active,
            deposit_account_id=f"dep-{uuid4().hex[:8]}",
            created_at=NOW - timedelta(hours=age_hours),
        )
    )
    db.commit()


def _seed(db):
    _user(db, balance="1500.50")  # frozen: paystack, money, no BVN
    blocked = _user(db, balance="300.00", bvn=True)  # paystack, money, has BVN: not frozen
    _active_account(db, blocked, age_hours=72)  # active but still on Paystack (blocked)
    _active_account(db, _user(db, balance="0.00"), age_hours=5)  # paystack, empty, active
    _user(db, balance="9000.00", provider=WalletProvider.anchor)  # not counted
    staged_user = _user(db, balance="500.00", provider=WalletProvider.anchor)
    ops_user = _user(db, balance="0.00", provider=WalletProvider.anchor)
    db.add_all(
        [
            AnchorWalletMigration(
                user_id=staged_user.id, amount_kobo=50_000, status=MigrationStatus.staged
            ),
            AnchorWalletMigration(
                user_id=ops_user.id, amount_kobo=70_000, status=MigrationStatus.needs_ops
            ),
        ]
    )
    db.commit()
    for completed_at in (NOW - timedelta(hours=1), NOW - timedelta(days=2)):
        tx = Transaction(
            user_id=staged_user.id,
            reference=f"r-{uuid4().hex[:8]}",
            type=TransactionType.wallet_funding,
            status=TransactionStatus.success,
            amount=Decimal("20.00"),
            fee=Decimal("0.00"),
        )
        db.add(tx)
        db.flush()
        db.add(
            AnchorBookTransfer(
                user_id=staged_user.id,
                transaction_id=tx.id,
                direction=BookDirection.credit,
                purpose=BookPurpose.dva_forward,
                status=BookStatus.completed,
                amount_kobo=2_000,
                base_reference=f"bk-{uuid4().hex[:10]}",
                completed_at=completed_at,
            )
        )
    db.commit()


def test_summary_counts_and_kobo_no_pii(db_session, logs):
    _seed(db_session)
    s = log_migration_summary(db_session, now=NOW)
    assert s == {
        "paystack_wallets": 3,
        "paystack_with_balance": 2,
        "paystack_balance_kobo": 180_050,
        "frozen_wallets": 1,
        "frozen_kobo": 150_050,
        "staged": 1,
        "staged_kobo": 50_000,
        "needs_ops": 1,
        "active_unmigrated": 2,
        "active_unmigrated_oldest_hours": 72,
        "forwarded_today": 1,
        "forwarded_today_kobo": 2_000,
    }
    info = logs.text("INFO")
    assert "anchor_migration_summary" in info
    for needle in ("paystack_wallets=3", "frozen_kobo=150050", "staged_kobo=50000",
                   "needs_ops=1", "active_unmigrated=2",
                   "active_unmigrated_oldest_hours=72", "forwarded_today=1"):
        assert needle in info
    assert "private.example" not in info and "Private Person" not in info
    assert "paystack_liability_nonzero" not in logs.text()  # no window set


def test_no_liability_error_before_the_window_ends(db_session, logs):
    _seed(db_session)
    db_session.add(AppSetting(key="anchor_dva_window_end", value="2027-02-01"))
    db_session.commit()
    log_migration_summary(db_session, now=NOW)  # the window's last day itself
    assert "paystack_liability_nonzero" not in logs.text()


def test_liability_error_after_the_window_with_counts_only(db_session, logs):
    _seed(db_session)
    db_session.add(AppSetting(key="anchor_dva_window_end", value="2027-01-31"))
    db_session.commit()
    log_migration_summary(db_session, now=NOW)
    err = logs.text("ERROR")
    assert "paystack_liability_nonzero" in err
    assert "wallets=2" in err and "kobo=180050" in err
    assert "private.example" not in err and "Private Person" not in err


def test_no_liability_error_when_paystack_side_is_empty(db_session, logs):
    _user(db_session, balance="0.00")
    _user(db_session, balance="800.00", provider=WalletProvider.anchor)
    db_session.add(AppSetting(key="anchor_dva_window_end", value="2027-01-31"))
    db_session.commit()
    log_migration_summary(db_session, now=NOW)
    assert "paystack_liability_nonzero" not in logs.text()
    assert "anchor_migration_summary" in logs.text("INFO")


def test_bad_window_setting_does_not_break_the_summary(db_session, logs):
    _seed(db_session)
    db_session.add(AppSetting(key="anchor_dva_window_end", value="soon"))
    db_session.commit()
    log_migration_summary(db_session, now=NOW)
    assert "anchor_migration_summary" in logs.text("INFO")
    assert "paystack_liability_nonzero" not in logs.text()


def test_task_is_scheduled_daily():
    from app.workers.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["anchor-migration-summary-daily"]
    assert entry["task"] == "app.workers.tasks.anchor_tasks.anchor_migration_summary"
    assert entry["schedule"].hour == {6} and entry["schedule"].minute == {0}


def test_summary_without_active_unmigrated_reports_zero(db_session, logs):
    _user(db_session, balance="10.00")
    s = log_migration_summary(db_session, now=NOW)
    assert s["active_unmigrated"] == 0 and s["active_unmigrated_oldest_hours"] == 0
