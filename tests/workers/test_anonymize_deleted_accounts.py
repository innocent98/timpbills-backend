import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.db.models.transaction import Transaction
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.push_token import PushToken


def _deleted_user(db, *, days_ago, email="d@e.co", phone="+2348100000031",
                  referral_code="REFCODE1"):
    u = User(id=uuid.uuid4(), email=email, phone=phone, full_name="Real Name",
             password_hash="x", is_active=False, referral_code=referral_code,
             deleted_at=datetime.now(UTC) - timedelta(days=days_ago))
    db.add(u); db.flush()
    db.add(Wallet(id=uuid.uuid4(), user_id=u.id, balance=Decimal("0.00"),
                  balance_cap=Decimal("50000.00")))
    db.add(Transaction(id=uuid.uuid4(), user_id=u.id, reference=f"T-{uuid.uuid4().hex[:8]}",
                       type=TransactionType.wallet_funding, status=TransactionStatus.success,
                       amount=Decimal("100.00"), fee=Decimal("0.00"), currency="NGN", meta={}))
    db.add(PushToken(id=uuid.uuid4(), user_id=u.id, fcm_token=f"tok-{uuid.uuid4().hex[:8]}",
                     platform="ios"))
    db.commit()
    return u


def _run(db):
    from app.workers.tasks import account_tasks as at
    orig = db.close
    db.close = lambda: None
    try:
        with patch.object(at, "SessionLocal", lambda: db):
            return at.anonymize_deleted_accounts()
    finally:
        db.close = orig


def test_over_grace_is_anonymized_ledger_kept(db_session):
    u = _deleted_user(db_session, days_ago=31)
    _run(db_session)
    db_session.expire_all()
    fresh = db_session.query(User).filter(User.id == u.id).one()
    assert fresh.anonymized_at is not None
    assert fresh.full_name == "Deleted User"
    assert fresh.email != "d@e.co" and "deleted" in fresh.email
    assert fresh.phone != "+2348100000031"
    assert fresh.referral_code != "REFCODE1" and fresh.referral_code is not None
    # ledger kept
    assert db_session.query(Transaction).filter(Transaction.user_id == u.id).count() == 1
    assert db_session.query(Wallet).filter(Wallet.user_id == u.id).count() == 1
    # PII child rows gone
    assert db_session.query(PushToken).filter(PushToken.user_id == u.id).count() == 0


def test_inside_grace_untouched(db_session):
    u = _deleted_user(db_session, days_ago=5, email="x@y.co", phone="+2348100000032")
    _run(db_session)
    db_session.expire_all()
    fresh = db_session.query(User).filter(User.id == u.id).one()
    assert fresh.anonymized_at is None and fresh.email == "x@y.co"


def test_rerun_is_noop(db_session):
    u = _deleted_user(db_session, days_ago=31, email="z@y.co", phone="+2348100000033")
    _run(db_session)
    db_session.expire_all()
    first = db_session.query(User).filter(User.id == u.id).one().anonymized_at
    _run(db_session)
    db_session.expire_all()
    assert db_session.query(User).filter(User.id == u.id).one().anonymized_at == first


def test_nonzero_balance_is_skipped_not_anonymized(db_session):
    # Money can land via the still-live DVA during the grace window (the
    # funding webhook doesn't check account state). Scrubbing this user
    # would orphan the funds under a dead identity — the sweep must skip.
    u = _deleted_user(db_session, days_ago=31, email="rich@y.co",
                       phone="+2348100000034", referral_code="REFCODE2")
    wallet = db_session.query(Wallet).filter(Wallet.user_id == u.id).one()
    wallet.balance = Decimal("500.00")
    db_session.commit()

    result = _run(db_session)

    db_session.expire_all()
    fresh = db_session.query(User).filter(User.id == u.id).one()
    assert fresh.anonymized_at is None
    assert fresh.email == "rich@y.co"
    assert fresh.full_name == "Real Name"
    assert fresh.referral_code == "REFCODE2"
    # Wallet + its balance kept exactly as-is.
    fresh_wallet = db_session.query(Wallet).filter(Wallet.user_id == u.id).one()
    assert fresh_wallet.balance == Decimal("500.00")
    assert result["anonymized"] == 0


def test_cancelled_deletion_between_select_and_lock_is_not_scrubbed(db_session):
    # Simulates the cancel_deletion-vs-sweep race: the row IS in the
    # initial batch selection (deleted_at <= cutoff), but by the time the
    # per-row FOR UPDATE lock is taken, deleted_at has been cleared by a
    # concurrent cancel_deletion() commit. The per-row re-check must
    # honour the fresh, locked state rather than the stale batch snapshot.
    u = _deleted_user(db_session, days_ago=31, email="cancelled@y.co",
                       phone="+2348100000035")

    orig_query = db_session.query
    call_count = {"n": 0}

    def _query_with_race(*args, **kwargs):
        if args and args[0] is User:
            call_count["n"] += 1
            if call_count["n"] == 2:
                # This is the per-row lock query for u. Simulate
                # cancel_deletion() having committed in between.
                db_session.execute(
                    User.__table__.update()
                    .where(User.id == u.id)
                    .values(deleted_at=None, is_active=True)
                )
                db_session.commit()
        return orig_query(*args, **kwargs)

    db_session.query = _query_with_race
    try:
        result = _run(db_session)
    finally:
        db_session.query = orig_query

    db_session.expire_all()
    fresh = db_session.query(User).filter(User.id == u.id).one()
    assert fresh.anonymized_at is None
    assert fresh.email == "cancelled@y.co"
    assert fresh.is_active is True
    assert result["anonymized"] == 0


def test_held_user_is_not_anonymized(db_session):
    """AML Task 5a: a restriction or suspension placed in the grace window may
    back an open alert, so the records stay until it is lifted."""
    from app.db.models._enums import UserAccessState

    u = _deleted_user(db_session, days_ago=31, email="held@e.co", phone="+2348100000039",
                      referral_code="REFHELD1")
    u.access_state = UserAccessState.suspended
    u.access_reason_code = "aml_alert"
    db_session.commit()
    _run(db_session)
    db_session.expire_all()
    fresh = db_session.query(User).filter(User.id == u.id).one()
    assert fresh.anonymized_at is None
    assert fresh.email == "held@e.co" and fresh.full_name == "Real Name"


def test_favourites_of_and_pointing_at_the_user_are_purged(db_session):
    from app.db.models.favourite import Favourite

    gone = _deleted_user(db_session, days_ago=31, email="fav@y.co", phone="+2348100000041",
                         referral_code="REFFAV01")
    keeper = _deleted_user(db_session, days_ago=1, email="keep@y.co", phone="+2348100000042",
                           referral_code="REFFAV02")
    db_session.add_all([
        Favourite(user_id=gone.id, kind="bank", name="THIRD PARTY", account_number="3003386977",
                  bank_code="000014", bank_name="B"),
        Favourite(user_id=keeper.id, kind="timpbills", counterparty_user_id=gone.id,
                  name="Real Name"),
        Favourite(user_id=keeper.id, kind="bank", name="UNRELATED", account_number="3003386978",
                  bank_code="000014", bank_name="B"),
    ])
    db_session.commit()
    _run(db_session)
    db_session.expire_all()
    left = db_session.query(Favourite).all()
    assert [f.name for f in left] == ["UNRELATED"]


def test_bank_favourite_of_the_users_timpbills_number_is_purged(db_session):
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
    from app.db.models.favourite import Favourite

    gone = _deleted_user(db_session, days_ago=31, email="nub@y.co", phone="+2348100000051",
                         referral_code="REFNUB01")
    keeper = _deleted_user(db_session, days_ago=1, email="k2@y.co", phone="+2348100000052",
                           referral_code="REFNUB02")
    db_session.add(AnchorAccount(user_id=gone.id, status=AnchorAccountStatus.active,
                                 account_number="9000000777"))
    db_session.add_all([
        Favourite(user_id=keeper.id, kind="bank", name="BVN NAME", account_number="9000000777",
                  bank_code="000023", bank_name="PROVIDUS BANK"),
        # same digits at another bank is somebody else's account: kept
        Favourite(user_id=keeper.id, kind="bank", name="OTHER BANK", account_number="9000000777",
                  bank_code="000014", bank_name="ACCESS BANK"),
    ])
    db_session.commit()
    _run(db_session)
    db_session.expire_all()
    assert [f.name for f in db_session.query(Favourite).all()] == ["OTHER BANK"]


def test_bank_favourite_purge_follows_the_configured_own_bank_code(db_session, monkeypatch):
    # Production issues 9PSB accounts: a row with no stored code is at the
    # configured bank, so the 9PSB favourite goes and the Providus one stays.
    from app.core.config import settings
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
    from app.db.models.favourite import Favourite

    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", "120001")
    gone = _deleted_user(db_session, days_ago=31, email="psb@y.co", phone="+2348100000061",
                         referral_code="REFPSB01")
    keeper = _deleted_user(db_session, days_ago=1, email="k3@y.co", phone="+2348100000062",
                           referral_code="REFPSB02")
    db_session.add(AnchorAccount(user_id=gone.id, status=AnchorAccountStatus.active,
                                 account_number="9000000888"))
    db_session.add_all([
        Favourite(user_id=keeper.id, kind="bank", name="AT 9PSB", account_number="9000000888",
                  bank_code="120001", bank_name="9 Payment Service Bank"),
        Favourite(user_id=keeper.id, kind="bank", name="AT PROVIDUS", account_number="9000000888",
                  bank_code="000023", bank_name="PROVIDUS BANK"),
    ])
    db_session.commit()
    _run(db_session)
    db_session.expire_all()
    assert [f.name for f in db_session.query(Favourite).all()] == ["AT PROVIDUS"]


def test_bank_favourite_purge_uses_the_rows_stored_code_over_the_setting(db_session, monkeypatch):
    # The row was issued at 9PSB (stored code): that is the account, even with the
    # setting still on Providus (say, staging's value copied by mistake).
    from app.core.config import settings
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
    from app.db.models.favourite import Favourite

    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", "000023")
    gone = _deleted_user(db_session, days_ago=31, email="sto@y.co", phone="+2348100000071",
                         referral_code="REFSTO01")
    keeper = _deleted_user(db_session, days_ago=1, email="k4@y.co", phone="+2348100000072",
                           referral_code="REFSTO02")
    db_session.add(AnchorAccount(user_id=gone.id, status=AnchorAccountStatus.active,
                                 account_number="9000000999", bank_code="120001"))
    db_session.add_all([
        Favourite(user_id=keeper.id, kind="bank", name="AT PROVIDUS", account_number="9000000999",
                  bank_code="000023", bank_name="PROVIDUS BANK"),
        Favourite(user_id=keeper.id, kind="bank", name="AT 9PSB", account_number="9000000999",
                  bank_code="120001", bank_name="9 Payment Service Bank"),
    ])
    db_session.commit()
    _run(db_session)
    db_session.expire_all()
    assert [f.name for f in db_session.query(Favourite).all()] == ["AT PROVIDUS"]


def test_inbox_notifications_are_purged_only_for_the_deleted_user(db_session):
    # Inbox bodies carry names, account numbers and amounts: PII, not ledger.
    from app.db.models.inbox_notification import InboxNotification

    gone = _deleted_user(db_session, days_ago=31, email="ibx@y.co", phone="+2348100000081",
                         referral_code="REFIBX01")
    keeper = _deleted_user(db_session, days_ago=1, email="ibk@y.co", phone="+2348100000082",
                           referral_code="REFIBX02")
    for uid in (gone.id, keeper.id):
        db_session.add(InboxNotification(user_id=uid, event="p2p_received",
                                         title="Money received", body="N500 from Ada Obi."))
    db_session.commit()
    _run(db_session)
    db_session.expire_all()
    assert db_session.query(InboxNotification).filter_by(user_id=gone.id).count() == 0
    assert db_session.query(InboxNotification).filter_by(user_id=keeper.id).count() == 1
