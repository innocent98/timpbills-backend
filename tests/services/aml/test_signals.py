"""Where the account signals come from: PIN lockout, a further device, face
login switched off; and the beat entry that runs the engine."""

import uuid
from unittest.mock import AsyncMock

import pytest

from app.core.request_context import RequestContext
from app.db.models.biometric_key import BiometricKey
from app.db.models.customer_security import SecurityEvent
from app.services import user_device_service
from app.services.pin_service import MAX_ATTEMPTS, PinService
from app.services.user_device_service import record_device
from app.workers.celery_app import celery_app
from tests.services.aml._data import make_user


def _kinds(db):
    return [e.kind for e in db.query(SecurityEvent).all()]


@pytest.mark.asyncio
async def test_a_pin_lockout_is_recorded_once(db):
    u = make_user(db)
    redis = AsyncMock()
    redis.incr.side_effect = list(range(1, MAX_ATTEMPTS + 2))
    svc = PinService(db=db, redis=redis)
    for _ in range(MAX_ATTEMPTS + 1):
        await svc._register_failed_pin(u.id)
    assert _kinds(db) == ["pin_locked"]


def test_only_a_further_device_is_recorded(db):
    user_device_service.clear_cache()
    u = make_user(db)
    ctx = lambda d: RequestContext(device_id=d, ip_address="102.0.0.1")  # noqa: E731
    record_device(db, u.id, ctx("first"))
    assert _kinds(db) == []
    record_device(db, u.id, ctx("second"))
    assert _kinds(db) == ["new_device"]


def test_turning_face_login_off_is_recorded_only_when_it_was_on(db):
    from app.services.biometric_service import BiometricService

    u = make_user(db)
    svc = BiometricService.__new__(BiometricService)
    svc._db = db
    svc._log = lambda *a, **k: None
    svc.revoke(user_id=u.id)
    assert _kinds(db) == []
    db.add(
        BiometricKey(
            user_id=u.id,
            key_id=uuid.uuid4(),
            device_id="d1",
            public_key="k",
            platform="ios",
        )
    )
    db.commit()
    svc.revoke(user_id=u.id)
    [event] = db.query(SecurityEvent).all()
    assert event.kind == "protection_changed"
    assert event.detail == {"applied": {"face_login": False}}


def test_the_engine_runs_every_five_minutes():
    entry = celery_app.conf.beat_schedule["aml-run-rules-every-5min"]
    assert entry["task"] == "app.workers.tasks.aml_tasks.run_rules"
    assert entry["schedule"].minute == set(range(0, 60, 5))
