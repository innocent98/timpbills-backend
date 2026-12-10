"""AML Task 6a: user_devices, one row per (user, app install), at most one
write an hour per pair, never failing the request it rides on."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.core.request_context import RequestContext
from app.db.models.user import User
from app.db.models.user_device import UserDevice
from app.services import user_device_service as uds

DEV = "0f8fad5b-d9cb-469f-a165-70867728950e"


@pytest.fixture(autouse=True)
def _fresh_cache():
    uds.clear_cache()
    yield
    uds.clear_cache()


def _user(db) -> User:
    u = User(
        id=uuid.uuid4(),
        email=f"d-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="Device Test",
        password_hash="x",
    )
    db.add(u)
    db.commit()
    return u


def _ctx(**kw):
    base = {"device_id": DEV, "ip_address": "203.0.113.9", "app_build": 11, "app_platform": "ios"}
    base.update(kw)
    return RequestContext(**base)


def _rows(db):
    db.expire_all()
    return db.query(UserDevice).all()


def test_first_request_records_the_device(db_session):
    u = _user(db_session)
    assert uds.record_device(db_session, u.id, _ctx()) is True
    (row,) = _rows(db_session)
    assert (row.user_id, row.device_id, row.last_ip, row.app_build, row.app_platform) == (
        u.id,
        DEV,
        "203.0.113.9",
        11,
        "ios",
    )


def test_no_device_header_records_nothing(db_session):
    u = _user(db_session)
    assert uds.record_device(db_session, u.id, _ctx(device_id=None)) is False
    assert uds.record_device(db_session, u.id, None) is False
    assert _rows(db_session) == []


def test_second_request_within_an_hour_does_not_write(db_session):
    u = _user(db_session)
    now = datetime.now(UTC)
    uds.record_device(db_session, u.id, _ctx(), now=now)
    assert (
        uds.record_device(
            db_session, u.id, _ctx(ip_address="198.51.100.1"), now=now + timedelta(minutes=30)
        )
        is False
    )
    assert _rows(db_session)[0].last_ip == "203.0.113.9"


def test_after_an_hour_updates_last_seen_and_keeps_first_seen(db_session):
    u = _user(db_session)
    now = datetime.now(UTC)
    uds.record_device(db_session, u.id, _ctx(), now=now)
    later = now + timedelta(hours=2)
    assert (
        uds.record_device(
            db_session, u.id, _ctx(ip_address="198.51.100.1", app_build=12), now=later
        )
        is True
    )
    (row,) = _rows(db_session)
    assert row.last_ip == "198.51.100.1" and row.app_build == 12
    assert row.last_seen_at.replace(tzinfo=UTC) == later
    assert row.first_seen_at.replace(tzinfo=UTC) == now


def test_a_new_process_does_not_duplicate_the_row(db_session):
    """The hourly cache is per process; the row is unique per (user, device)."""
    u = _user(db_session)
    uds.record_device(db_session, u.id, _ctx())
    uds.clear_cache()
    uds.record_device(db_session, u.id, _ctx())
    assert len(_rows(db_session)) == 1


def test_one_device_many_users_gives_one_row_each(db_session):
    users = [_user(db_session) for _ in range(3)]
    for u in users:
        uds.record_device(db_session, u.id, _ctx())
    assert db_session.query(UserDevice).filter_by(device_id=DEV).count() == 3


def test_write_error_is_swallowed_and_session_usable(db_session, monkeypatch):
    u = _user(db_session)

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(db_session, "commit", boom)
    assert uds.record_device(db_session, u.id, _ctx()) is False
    monkeypatch.undo()
    assert db_session.query(User).filter_by(id=u.id).one() is not None


def test_rotating_device_ids_are_capped_per_user(db_session, monkeypatch):
    """X-Device-Id is client chosen: a user cannot grow the table without bound."""
    monkeypatch.setattr(uds, "MAX_DEVICES_PER_USER", 3)
    u = _user(db_session)
    for i in range(6):
        uds.record_device(db_session, u.id, _ctx(device_id=f"rotating-{i:04d}"))
    assert db_session.query(UserDevice).filter_by(user_id=u.id).count() == 3
