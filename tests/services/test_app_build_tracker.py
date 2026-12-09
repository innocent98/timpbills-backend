"""Last seen app build recording (finding h).

``record_last_seen`` runs on every authenticated request, so the rules are:
write at most once an hour per user unless the build changed, decide from the
already loaded user row (no extra read), and never raise."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import text

from app.db.models.user import KycLevel, User
from app.services import app_build_tracker
from app.services.app_build_tracker import record_last_seen

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def _user(db, **kw):
    user = User(
        phone=f"+23480{uuid4().int % 10**8:08d}",
        email=f"{uuid4().hex[:10]}@example.com",
        full_name="Seen User",
        password_hash="x",
        referral_code=f"LS{uuid4().hex[:6].upper()}",
        kyc_level=KycLevel.tier_1,
        is_active=True,
        **kw,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _row(db, user):
    return db.execute(
        text(
            "SELECT last_seen_app_build, last_seen_app_platform, last_seen_at "
            "FROM users WHERE id = :id"
        ),
        {"id": user.id.hex},
    ).one()


def test_first_request_records_build_platform_and_time(db_session):
    user = _user(db_session)
    assert record_last_seen(db_session, user, "1.2.8+11", "ios", now=NOW) is True
    db_session.refresh(user)
    assert user.last_seen_app_build == 11
    assert user.last_seen_app_platform == "ios"
    assert user.last_seen_at.replace(tzinfo=UTC) == NOW


def test_missing_header_stores_null_build_with_fresh_time(db_session):
    user = _user(db_session)
    assert record_last_seen(db_session, user, None, None, now=NOW) is True
    db_session.refresh(user)
    assert user.last_seen_app_build is None
    assert user.last_seen_app_platform is None
    assert user.last_seen_at.replace(tzinfo=UTC) == NOW


def test_unparseable_header_counts_as_missing(db_session):
    user = _user(db_session)
    record_last_seen(db_session, user, "garbage", "android", now=NOW)
    db_session.refresh(user)
    assert user.last_seen_app_build is None
    assert user.last_seen_app_platform == "android"


def test_unknown_platform_is_not_stored(db_session):
    user = _user(db_session)
    record_last_seen(db_session, user, "1.2.8+11", "web", now=NOW)
    db_session.refresh(user)
    assert user.last_seen_app_build == 11
    assert user.last_seen_app_platform is None


def test_platform_is_case_insensitive(db_session):
    user = _user(db_session)
    record_last_seen(db_session, user, "1.2.8+11", " IOS ", now=NOW)
    db_session.refresh(user)
    assert user.last_seen_app_platform == "ios"


def test_second_request_within_an_hour_does_not_write(db_session):
    user = _user(db_session)
    record_last_seen(db_session, user, "1.2.8+11", "ios", now=NOW)
    later = NOW + timedelta(minutes=59)
    assert record_last_seen(db_session, user, "1.2.8+11", "ios", now=later) is False
    db_session.refresh(user)
    assert user.last_seen_at.replace(tzinfo=UTC) == NOW


def test_request_after_an_hour_writes_again(db_session):
    user = _user(db_session)
    record_last_seen(db_session, user, "1.2.8+11", "ios", now=NOW)
    later = NOW + timedelta(hours=1, seconds=1)
    assert record_last_seen(db_session, user, "1.2.8+11", "ios", now=later) is True
    db_session.refresh(user)
    assert user.last_seen_at.replace(tzinfo=UTC) == later


def test_build_change_within_the_hour_writes_immediately(db_session):
    user = _user(db_session)
    record_last_seen(db_session, user, "1.2.7+10", "android", now=NOW)
    soon = NOW + timedelta(minutes=5)
    assert record_last_seen(db_session, user, "1.2.8+11", "android", now=soon) is True
    db_session.refresh(user)
    assert user.last_seen_app_build == 11
    assert user.last_seen_at.replace(tzinfo=UTC) == soon


def test_platform_change_within_the_hour_writes_immediately(db_session):
    user = _user(db_session)
    record_last_seen(db_session, user, "1.2.8+11", "android", now=NOW)
    soon = NOW + timedelta(minutes=5)
    assert record_last_seen(db_session, user, "1.2.8+11", "ios", now=soon) is True


def test_going_from_a_build_to_no_header_counts_as_a_change(db_session):
    user = _user(db_session)
    record_last_seen(db_session, user, "1.2.8+11", "ios", now=NOW)
    soon = NOW + timedelta(minutes=5)
    assert record_last_seen(db_session, user, None, None, now=soon) is True
    db_session.refresh(user)
    assert user.last_seen_app_build is None


def test_naive_stored_timestamp_is_handled(db_session):
    """SQLite hands back naive datetimes; Postgres hands back aware ones."""
    user = _user(db_session, last_seen_at=NOW.replace(tzinfo=None))
    assert record_last_seen(db_session, user, None, None, now=NOW + timedelta(minutes=1)) is False


def test_write_error_is_swallowed_and_logged(db_session, monkeypatch):
    user = _user(db_session)

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(db_session, "execute", boom)
    assert record_last_seen(db_session, user, "1.2.8+11", "ios", now=NOW) is False


def test_write_error_leaves_session_usable(db_session, monkeypatch):
    user = _user(db_session)
    real_commit = db_session.commit
    calls = {"n": 0}

    def flaky_commit():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("commit failed")
        return real_commit()

    monkeypatch.setattr(db_session, "commit", flaky_commit)
    assert record_last_seen(db_session, user, "1.2.8+11", "ios", now=NOW) is False
    # The session was rolled back, so a later query still works.
    assert db_session.query(User).count() == 1


def test_interval_is_one_hour():
    assert app_build_tracker.RECORD_INTERVAL == timedelta(hours=1)
