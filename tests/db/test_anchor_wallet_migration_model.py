from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.models._enums import BookPurpose, MigrationStatus, SpendLockReason
from app.db.models.anchor_wallet_migration import AnchorWalletMigration
from app.db.models.user import User


def _user(db):
    s = uuid4().hex[:8]
    u = User(
        email=f"mig_{s}@example.com",
        phone=f"+234803{s[:7]}",
        full_name="Mig",
        password_hash="x",
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_one_migration_per_user(db_session):
    u = _user(db_session)
    db_session.add(AnchorWalletMigration(user_id=u.id, amount_kobo=500))
    db_session.commit()
    db_session.add(AnchorWalletMigration(user_id=u.id, amount_kobo=700))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_amount_non_negative(db_session):
    u = _user(db_session)
    db_session.add(AnchorWalletMigration(user_id=u.id, amount_kobo=0))
    db_session.commit()
    u2 = _user(db_session)
    db_session.add(AnchorWalletMigration(user_id=u2.id, amount_kobo=-1))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_new_enum_members_present(db_session):
    assert BookPurpose.migration.value == "migration"
    assert BookPurpose.dva_forward.value == "dva_forward"
    assert SpendLockReason.migrating.value == "migrating"
    assert {m.value for m in MigrationStatus} == {"staged", "completed", "retrying", "needs_ops"}
    u = _user(db_session)
    row = AnchorWalletMigration(user_id=u.id, amount_kobo=1)
    db_session.add(row)
    db_session.commit()
    db_session.refresh(row)
    assert row.status == MigrationStatus.staged
    assert row.book_transfer_id is None
    assert row.created_at is not None
