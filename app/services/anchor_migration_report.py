"""Daily migration report (phase 7, L19): counts and kobo only, never ids.

``log_migration_summary`` writes one INFO line, ``anchor_migration_summary``,
so ops can watch the Paystack side go to zero. After the app setting
``anchor_dva_window_end`` (a date, ``YYYY-MM-DD``) has passed it also writes
ERROR ``paystack_liability_nonzero`` while any ``paystack`` wallet still holds
money. That is expected for no-BVN users (N7): it is a report, not drift. The
daily beat schedule is what makes it "once a day".
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import (
    BookPurpose,
    BookStatus,
    MigrationStatus,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.anchor_wallet_migration import AnchorWalletMigration
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services.app_setting_service import AppSettingService

WINDOW_END_SETTING = "anchor_dva_window_end"


def _kobo_sum(value: Any) -> int:
    return int((Decimal(str(value or 0)) * 100).to_integral_value())


def _window_end(db: Session) -> date | None:
    raw = AppSettingService(db=db).get_str(WINDOW_END_SETTING, default="")
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        log.warning("anchor_dva_window_end_invalid")
        return None


def collect_summary(db: Session, *, now: datetime) -> dict[str, int]:
    paystack = Wallet.provider == WalletProvider.paystack
    held = Wallet.balance > 0
    wallets = db.query(func.count(Wallet.id)).filter(paystack).scalar() or 0
    with_balance, balance = db.query(
        func.count(Wallet.id), func.coalesce(func.sum(Wallet.balance), 0)
    ).filter(paystack, held).one()
    frozen, frozen_total = (
        db.query(func.count(Wallet.id), func.coalesce(func.sum(Wallet.balance), 0))
        .join(User, User.id == Wallet.user_id)
        .filter(paystack, held, User.bvn_bidx.is_(None))
        .one()
    )
    staged, staged_kobo = db.query(
        func.count(AnchorWalletMigration.id),
        func.coalesce(func.sum(AnchorWalletMigration.amount_kobo), 0),
    ).filter(AnchorWalletMigration.status == MigrationStatus.staged).one()
    needs_ops = (
        db.query(func.count(AnchorWalletMigration.id))
        .filter(AnchorWalletMigration.status == MigrationStatus.needs_ops)
        .scalar()
        or 0
    )
    # Active Anchor account, wallet still on Paystack: the users the task and
    # script have not managed to move (blocked, retrying, needs_ops, or not tried).
    stuck, oldest = (
        db.query(func.count(AnchorAccount.id), func.min(AnchorAccount.created_at))
        .join(Wallet, Wallet.user_id == AnchorAccount.user_id)
        .filter(AnchorAccount.status == AnchorAccountStatus.active, paystack)
        .one()
    )
    oldest_hours = 0
    if oldest is not None:
        if oldest.tzinfo is None:
            oldest = oldest.replace(tzinfo=UTC)
        oldest_hours = max(int((now - oldest).total_seconds() // 3600), 0)
    start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    fwd, fwd_kobo = db.query(
        func.count(AnchorBookTransfer.id),
        func.coalesce(func.sum(AnchorBookTransfer.amount_kobo), 0),
    ).filter(
        AnchorBookTransfer.purpose == BookPurpose.dva_forward,
        AnchorBookTransfer.status == BookStatus.completed,
        AnchorBookTransfer.completed_at >= start,
    ).one()
    return {
        "paystack_wallets": int(wallets),
        "paystack_with_balance": int(with_balance),
        "paystack_balance_kobo": _kobo_sum(balance),
        "frozen_wallets": int(frozen),
        "frozen_kobo": _kobo_sum(frozen_total),
        "staged": int(staged),
        "staged_kobo": int(staged_kobo),
        "needs_ops": int(needs_ops),
        "active_unmigrated": int(stuck),
        "active_unmigrated_oldest_hours": oldest_hours,
        "forwarded_today": int(fwd),
        "forwarded_today_kobo": int(fwd_kobo),
    }


def log_migration_summary(db: Session, *, now: datetime | None = None) -> dict[str, int]:
    now = now or datetime.now(UTC)
    s = collect_summary(db, now=now)
    log.info(
        "anchor_migration_summary paystack_wallets=%s paystack_with_balance=%s "
        "paystack_balance_kobo=%s frozen_wallets=%s frozen_kobo=%s staged=%s "
        "staged_kobo=%s needs_ops=%s active_unmigrated=%s "
        "active_unmigrated_oldest_hours=%s forwarded_today=%s forwarded_today_kobo=%s",
        s["paystack_wallets"],
        s["paystack_with_balance"],
        s["paystack_balance_kobo"],
        s["frozen_wallets"],
        s["frozen_kobo"],
        s["staged"],
        s["staged_kobo"],
        s["needs_ops"],
        s["active_unmigrated"],
        s["active_unmigrated_oldest_hours"],
        s["forwarded_today"],
        s["forwarded_today_kobo"],
    )
    end = _window_end(db)
    if end is not None and now.astimezone(UTC).date() > end and s["paystack_with_balance"] > 0:
        log.error(
            "paystack_liability_nonzero wallets=%s kobo=%s frozen_wallets=%s frozen_kobo=%s",
            s["paystack_with_balance"],
            s["paystack_balance_kobo"],
            s["frozen_wallets"],
            s["frozen_kobo"],
        )
    return s
