"""Postgres-only: two super admins demoting each other must not leave zero."""
from app.core.security import hash_password
from app.db.models.admin_user import AdminRole, AdminUser
from app.services.admin_management_service import AdminManagementError, AdminManagementService


def test_two_super_admins_cannot_demote_each_other_at_once(pg, race):
    boot = pg.factory()
    a = AdminUser(email="a@x.com", password_hash=hash_password("pw"), full_name="A",
                  role=AdminRole.superadmin)
    b = AdminUser(email="b@x.com", password_hash=hash_password("pw"), full_name="B",
                  role=AdminRole.superadmin)
    boot.add_all([a, b])
    boot.commit()
    a_id, b_id = a.id, b.id

    def demote(actor_id, target_id):
        async def job(r):
            actor = r.session.get(AdminUser, actor_id)
            r.sync()
            try:
                AdminManagementService(r.session).update(
                    actor=actor, admin_id=target_id, role=AdminRole.support, is_active=None,
                    reason="race test",
                )
            except AdminManagementError as exc:
                assert exc.code == "LAST_SUPERADMIN"

        return job

    outcomes = race(demote(a_id, b_id), demote(b_id, a_id))
    assert [o.error for o in outcomes] == [None, None]
    check = pg.factory()
    left = check.query(AdminUser).filter(
        AdminUser.role == AdminRole.superadmin, AdminUser.is_active.is_(True)
    ).count()
    assert left == 1
