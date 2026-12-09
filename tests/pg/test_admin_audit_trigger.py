"""Postgres-only: the append-only trigger and the advisory-locked chain (Task 1).

Review Focus 4: nobody, including the application role, can update or delete
audit rows; concurrent inserts must keep the hash chain linear.
"""
import uuid

import pytest
from sqlalchemy import func, text
from sqlalchemy.exc import DBAPIError

from app.core.security import hash_password
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminUser
from app.services.admin_audit_service import AdminAuditService


def _admin(session):
    a = AdminUser(
        email=f"pg{uuid.uuid4().hex[:6]}@x.com", password_hash=hash_password("pw"), full_name="Ops"
    )
    session.add(a)
    session.commit()
    return a


def _seed(pg, n=2):
    s = pg.factory()
    admin = _admin(s)
    ids = []
    for i in range(n):
        ids.append(
            AdminAuditService.record(
                s, actor=admin, action="user.update", target_type="user", target_id=str(i)
            ).id
        )
    s.commit()
    return s, ids


def test_trigger_blocks_update_delete_truncate(pg):
    s, ids = _seed(pg)
    for sql in (
        f"UPDATE admin_audit_log SET reason = 'x' WHERE id = {ids[0]}",
        f"DELETE FROM admin_audit_log WHERE id = {ids[0]}",
        "TRUNCATE admin_audit_log",
    ):
        with pytest.raises(DBAPIError, match="append-only"):
            s.execute(text(sql))
        s.rollback()
    # the rows are still there and the chain is intact
    assert s.query(AdminAuditLog).filter(AdminAuditLog.id.in_(ids)).count() == 2
    assert AdminAuditService.verify_chain(s).ok is True


def test_trigger_blocks_even_for_a_fresh_connection_as_the_app_role(pg):
    _s, ids = _seed(pg, n=1)
    s2 = pg.factory()
    with pytest.raises(DBAPIError, match="append-only"):
        s2.execute(text("DELETE FROM admin_audit_log"))
    s2.rollback()
    assert s2.query(AdminAuditLog).filter(AdminAuditLog.id == ids[0]).count() == 1


def test_concurrent_inserts_keep_linear_chain(pg, race):
    boot = pg.factory()
    admin = _admin(boot)
    admin_id = admin.id
    # The audit table is never truncated (and may be the migration-built one in
    # public), so count only the rows this test adds.
    start_id = boot.query(func.coalesce(func.max(AdminAuditLog.id), 0)).scalar()

    def make_job(tag):
        async def job(r):
            actor = r.session.get(AdminUser, admin_id)
            r.sync()
            for i in range(10):
                AdminAuditService.record(
                    r.session, actor=actor, action="user.update", target_type="user",
                    target_id=f"{tag}-{i}",
                )
                r.session.commit()

        return job

    outcomes = race(make_job("a"), make_job("b"), make_job("c"))
    assert [o.error for o in outcomes] == [None, None, None]

    check = pg.factory()
    rows = check.query(AdminAuditLog).filter(AdminAuditLog.id > start_id).count()
    assert rows == 30
    rep = AdminAuditService.verify_chain(check)
    assert rep.ok is True, rep
    # no two rows share a prev_hash (a fork would)
    dup = check.execute(
        text(
            "SELECT count(*) FROM (SELECT prev_hash FROM admin_audit_log "
            "GROUP BY prev_hash HAVING count(*) > 1) d"
        )
    ).scalar()
    assert dup == 0


def test_jsonb_round_trip_keeps_the_chain_valid(pg):
    """before/after go through JSONB (key order and whitespace normalised) and a
    timestamptz column: verify_chain must still recompute the same hashes."""
    s = pg.factory()
    admin = _admin(s)
    AdminAuditService.record(
        s, actor=admin, action="user.update", target_type="user", target_id="u1",
        before={"z": 1, "a": {"y": True, "b": None}, "email": "ada@example.com"},
        after={"amount": "1500.00", "list": [3, 1, 2], "uni": "café ₦"},
        reason="unicode ₦ and 'quotes'",
    )
    s.commit()
    fresh = pg.factory()
    assert AdminAuditService.verify_chain(fresh).ok is True
