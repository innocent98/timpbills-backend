from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import User


def _user(db, bidx=None):
    s = uuid4().hex[:8]
    u = User(
        email=f"anc_{s}@example.com",
        phone=f"+234802{s[:7]}",
        full_name="Anc",
        password_hash="x",
        bvn_bidx=bidx,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_one_anchor_account_per_user(db_session):
    u = _user(db_session)
    db_session.add(AnchorAccount(user_id=u.id))
    db_session.commit()
    db_session.add(AnchorAccount(user_id=u.id))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_bvn_bidx_unique(db_session):
    bidx = "a" * 64
    _user(db_session, bidx=bidx)
    s = uuid4().hex[:8]
    db_session.add(
        User(
            email=f"anc2_{s}@example.com",
            phone=f"+234803{s[:7]}",
            full_name="Anc2",
            password_hash="x",
            bvn_bidx=bidx,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_default_status_awaiting_bvn(db_session):
    u = _user(db_session)
    row = AnchorAccount(user_id=u.id)
    db_session.add(row)
    db_session.commit()
    db_session.refresh(row)
    assert row.status == AnchorAccountStatus.awaiting_bvn
    assert row.attempts == 0
    assert u.anchor_account.id == row.id
