"""scripts/app_build_adoption.py: read-only totals, no user data in the output."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.db.models.user import KycLevel, User
from scripts import app_build_adoption as script

NOW = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
TARGET = 11


def _user(db, *, build=None, platform=None, seen=NOW - timedelta(days=1), **kw):
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Obi",
        password_hash="x",
        kyc_level=KycLevel.tier_1,
        last_seen_app_build=build,
        last_seen_app_platform=platform,
        last_seen_at=seen,
        **kw,
    )
    db.add(u)
    db.commit()
    return u


def _run(db, target=TARGET, threshold=5.0):
    lines: list[str] = []
    code = script.run(db, target, threshold_pct=threshold, now=NOW, out=lines.append)
    return code, lines


def _kv(lines):
    return dict(line.split("=", 1) for line in lines if "=" in line)


def test_counts_by_platform_and_bucket(db_session):
    _user(db_session, build=12, platform="ios")
    _user(db_session, build=11, platform="ios")
    _user(db_session, build=10, platform="ios")  # below target, sends header
    _user(db_session, build=12, platform="android")
    _user(db_session, build=None, platform=None)  # pre-R1: no header, no platform
    code, lines = _run(db_session)
    kv = _kv(lines)
    assert code == 0
    assert kv["active_total"] == "5"
    assert kv["ios_r1_plus"] == "2"
    assert kv["ios_below_target"] == "1"
    assert kv["ios_pre_r1"] == "0"
    assert kv["android_r1_plus"] == "1"
    assert kv["unknown_pre_r1"] == "1"
    assert kv["pre_r1_total"] == "1"
    assert kv["r1_plus_total"] == "3"
    assert kv["below_target_total"] == "1"


def test_only_users_active_in_last_30_days_count(db_session):
    _user(db_session, build=12, platform="ios")
    _user(db_session, build=None, seen=NOW - timedelta(days=30, seconds=1))
    _user(db_session, build=None, seen=None)  # never seen since recording began
    _, lines = _run(db_session)
    assert _kv(lines)["active_total"] == "1"


def test_deleted_and_inactive_users_are_excluded(db_session):
    _user(db_session, build=12, platform="ios")
    _user(db_session, build=None, deleted_at=NOW - timedelta(days=2))
    _user(db_session, build=None, is_active=False)
    _, lines = _run(db_session)
    assert _kv(lines)["active_total"] == "1"


def test_go_when_blocked_share_under_threshold(db_session):
    for _ in range(19):
        _user(db_session, build=12, platform="android")
    _user(db_session, build=None)  # 1 of 20 = exactly 5.0%: not under, so NO-GO
    _, lines = _run(db_session)
    assert _kv(lines)["go_no_go"].startswith("NO-GO")
    _user(db_session, build=12, platform="android")  # 1 of 21 = 4.8%
    _, lines = _run(db_session)
    kv = _kv(lines)
    assert kv["go_no_go"].startswith("GO")
    assert kv["blocked_pct"] == "4.8"


def test_blocked_share_includes_below_target(db_session):
    for _ in range(19):
        _user(db_session, build=12, platform="ios")
    _user(db_session, build=10, platform="ios")
    _user(db_session, build=None)
    _, lines = _run(db_session)
    kv = _kv(lines)
    assert kv["blocked_total"] == "2"
    assert kv["go_no_go"].startswith("NO-GO")


def test_no_active_users_is_no_go(db_session):
    code, lines = _run(db_session)
    kv = _kv(lines)
    assert code == 0
    assert kv["active_total"] == "0"
    assert kv["go_no_go"].startswith("NO-GO")
    assert "no_active_users" in kv["go_no_go"]


def test_output_has_no_user_data(db_session):
    u = _user(db_session, build=None)
    _, lines = _run(db_session)
    text = "\n".join(lines)
    assert u.email not in text
    assert str(u.id) not in text
    assert u.phone not in text
    assert "Ada" not in text


def test_script_is_read_only(db_session):
    u = _user(db_session, build=None)
    before = u.last_seen_at
    _run(db_session)
    db_session.refresh(u)
    assert u.last_seen_at == before
    assert not db_session.new and not db_session.dirty


def test_bad_arguments_are_refused(db_session):
    lines: list[str] = []
    assert script.run(db_session, 0, now=NOW, out=lines.append) == script.EXIT_BAD_ARGS
    assert script.run(db_session, TARGET, threshold_pct=0, now=NOW, out=lines.append) == (
        script.EXIT_BAD_ARGS
    )
    assert script.run(db_session, TARGET, threshold_pct=101, now=NOW, out=lines.append) == (
        script.EXIT_BAD_ARGS
    )
