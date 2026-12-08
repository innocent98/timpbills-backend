"""Phase 7 migration notices (L14, N8): exact copy, no dashes, category security,
and the moved notice goes out once per user."""

import re
from decimal import Decimal
from uuid import uuid4

import pytest

from app.db.models._enums import MigrationStatus, WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_wallet_migration import AnchorWalletMigration
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.integrations.email.renderer import render_email
from app.services.notification_service import (
    EVENT_CATEGORY,
    NotificationCategory,
    NotificationEvent,
    _email_subject,
    _push_copy,
    _ResolvedPrefs,
    build_account_moved_context,
    build_bvn_needed_context,
    build_dva_retiring_context,
    build_frozen_reminder_context,
)
from app.services.wallet_migration_service import notify_account_moved

DASH = re.compile("[–—]")

MOVED = build_account_moved_context(bank_name="Providus Bank", account_number="5500000001")
BVN = build_bvn_needed_context(amount=Decimal("1500"))
DVA = build_dva_retiring_context(
    date_text="12 January 2027", bank_name="Providus Bank", account_number="5500000001"
)
FROZEN = build_frozen_reminder_context(amount=Decimal("1500"))

CASES = [
    (
        NotificationEvent.anchor_account_moved,
        MOVED,
        "Your new Timpbills account",
        "Your balance is now in your new account: Providus Bank, 5500000001. "
        "Use this number to add money from any bank.",
        "Your new Timpbills account number",
    ),
    (
        NotificationEvent.anchor_bvn_needed,
        BVN,
        "Verify your BVN",
        "Timpbills accounts now need a BVN. Your balance of ₦1,500.00 is safe. "
        "Verify your BVN in the app to use it.",
        "Verify your BVN to use your balance",
    ),
    (
        NotificationEvent.dva_retiring_reminder,
        DVA,
        "Your old account number stops soon",
        "From 12 January 2027, money sent to your old Timpbills account number will not "
        "arrive. Use your new number: Providus Bank, 5500000001.",
        "Your old Timpbills account number stops soon",
    ),
    (
        NotificationEvent.frozen_balance_reminder,
        FROZEN,
        "Verify your BVN",
        "Your balance of ₦1,500.00 is safe. Verify your BVN in the app to use it.",
        "Your Timpbills balance is waiting for you",
    ),
]


@pytest.mark.parametrize(("event", "ctx", "title", "body", "subject"), CASES)
def test_exact_copy_no_dashes_and_security_category(event, ctx, title, body, subject):
    copy = _push_copy(event, ctx)
    assert (copy.title, copy.body) == (title, body)
    assert _email_subject(event, ctx) == subject
    assert not DASH.search(copy.title + copy.body + subject)
    html, text = render_email(event.value, ctx)
    assert not DASH.search(html + text)
    assert body in text  # the email says what the push says
    assert EVENT_CATEGORY[event] is NotificationCategory.security


@pytest.mark.parametrize("event", [c[0] for c in CASES])
def test_security_notices_cannot_be_switched_off(event):
    off = _ResolvedPrefs(
        transaction_alerts=False,
        referral_updates=False,
        promotions=False,
        email_notifications=False,
    )
    assert off.push_allowed(EVENT_CATEGORY[event]) is True


def test_bvn_needed_without_balance_never_says_zero_is_safe():
    ctx = build_bvn_needed_context(amount=Decimal("0"))
    copy = _push_copy(NotificationEvent.anchor_bvn_needed, ctx)
    assert "₦" not in copy.body and "safe" not in copy.body
    assert copy.title == "Verify your BVN"
    html, text = render_email("anchor_bvn_needed", ctx)
    assert "₦" not in html + text
    assert not DASH.search(copy.body + html + text)


# ── moved notice: once per user ──────────────────────────────────────────────


@pytest.fixture
def sent(monkeypatch):
    calls: list[dict] = []
    from app.workers.tasks import notification_tasks

    monkeypatch.setattr(notification_tasks, "dispatch_delay", lambda **kw: calls.append(kw))
    return calls


def _migrated_user(db, *, status=MigrationStatus.completed, account_number="5500000001"):
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Obi",
        password_hash="x",
        kyc_level=KycLevel.tier_3,
    )
    db.add(u)
    db.commit()
    db.add(
        AnchorAccount(
            user_id=u.id,
            status=AnchorAccountStatus.active,
            deposit_account_id=f"dep-{uuid4().hex[:8]}",
            account_number=account_number,
            bank_name="providus bank",
        )
    )
    db.add(Wallet(user_id=u.id, balance=Decimal("0"), provider=WalletProvider.anchor))
    db.add(AnchorWalletMigration(user_id=u.id, amount_kobo=0, status=status))
    db.commit()
    return u


def _row(db, user):
    db.expire_all()
    return db.query(AnchorWalletMigration).filter_by(user_id=user.id).one()


def test_moved_notice_once_per_user(db_session, sent):
    u = _migrated_user(db_session)
    assert notify_account_moved(db_session, u.id) is True
    assert notify_account_moved(db_session, u.id) is False  # a rerun never resends
    assert len(sent) == 1
    (call,) = sent
    assert call["event"] is NotificationEvent.anchor_account_moved
    assert call["user_id"] == str(u.id) and call["user_email"] == u.email
    assert call["context"] == {"bank_name": "Providus Bank", "account_number": "5500000001"}
    assert _row(db_session, u).notified_at is not None


def test_moved_notice_waits_for_a_completed_migration(db_session, sent):
    u = _migrated_user(db_session, status=MigrationStatus.staged)
    assert notify_account_moved(db_session, u.id) is False
    assert sent == [] and _row(db_session, u).notified_at is None


def test_moved_notice_needs_an_account_number(db_session, sent):
    u = _migrated_user(db_session, account_number=None)
    assert notify_account_moved(db_session, u.id) is False
    assert sent == [] and _row(db_session, u).notified_at is None


def test_failed_enqueue_releases_the_claim_for_the_backfill(db_session, monkeypatch):
    u = _migrated_user(db_session)
    from app.workers.tasks import notification_tasks

    def boom(**_kw):
        raise RuntimeError("broker down")

    monkeypatch.setattr(notification_tasks, "dispatch_delay", boom)
    assert notify_account_moved(db_session, u.id) is False
    assert _row(db_session, u).notified_at is None  # backfill will pick it up
    monkeypatch.setattr(notification_tasks, "dispatch_delay", lambda **_kw: None)
    assert notify_account_moved(db_session, u.id) is True
