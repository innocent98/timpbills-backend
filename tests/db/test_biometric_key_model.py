from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.core.security import hash_pin
from app.db.models.biometric_key import BiometricKey
from app.db.models.user import User


def _user(db):
    s = uuid4().hex[:8]
    u = User(email=f"bio_{s}@example.com", phone=f"+234801{s[:7]}", full_name="Bio",
             password_hash="x", pin_hash=hash_pin("1357"))
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_one_key_per_user(db_session):
    u = _user(db_session)
    db_session.add(BiometricKey(user_id=u.id, device_id="dev_aaaaaaaaaaaaaaaa", public_key="AAA", platform="ios"))
    db_session.commit()
    db_session.add(BiometricKey(user_id=u.id, device_id="dev_bbbbbbbbbbbbbbbb", public_key="BBB", platform="android"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_roundtrip(db_session):
    u = _user(db_session)
    row = BiometricKey(user_id=u.id, device_id="dev_cccccccccccccccc", public_key="CCC", platform="ios")
    db_session.add(row)
    db_session.commit()
    db_session.refresh(row)
    assert row.id is not None and row.last_used_at is None and row.created_at is not None
