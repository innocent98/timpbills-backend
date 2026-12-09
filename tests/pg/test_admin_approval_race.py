"""Postgres-only: two approvers clicking at once execute the action once."""
from app.core.security import hash_password
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.app_setting import AppSetting
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService


def test_concurrent_approvals_execute_once(pg, race):
    boot = pg.factory()
    maker = AdminUser(email="m@x.com", password_hash=hash_password("pw"), full_name="M",
                      role=AdminRole.finance)
    b1 = AdminUser(email="b1@x.com", password_hash=hash_password("pw"), full_name="B1",
                   role=AdminRole.superadmin)
    b2 = AdminUser(email="b2@x.com", password_hash=hash_password("pw"), full_name="B2",
                   role=AdminRole.superadmin)
    boot.add_all([maker, b1, b2])
    boot.commit()
    approval = AdminApprovalService.request(
        boot, actor=maker, action_type="setting.change",
        payload={"key": "refund_approval_threshold", "value": "60000.00"}, reason="finance asked",
    )
    approval_id, ids = approval.id, [b1.id, b2.id]

    def approve(admin_id):
        async def job(r):
            admin = r.session.get(AdminUser, admin_id)
            r.sync()
            try:
                AdminApprovalService.approve(r.session, approver=admin, approval_id=approval_id)
            except AdminApprovalError as exc:
                assert exc.code == "APPROVAL_NOT_PENDING"

        return job

    outcomes = race(approve(ids[0]), approve(ids[1]))
    assert [o.error for o in outcomes] == [None, None]
    check = pg.factory()
    assert check.get(AppSetting, "refund_approval_threshold").value == "60000.00"
    # scoped to this approval: other tests may leave audit rows in a shared table
    mine = check.query(AdminAuditLog).filter(AdminAuditLog.approval_id == approval_id)
    assert mine.filter(AdminAuditLog.action == "setting.change").count() == 1
    assert mine.filter(AdminAuditLog.action == "approval.approved").count() == 1


def test_identical_pending_requests_are_one_row(pg, race):
    boot = pg.factory()
    maker = AdminUser(email="m@x.com", password_hash=hash_password("pw"), full_name="M",
                      role=AdminRole.finance)
    boot.add(maker)
    boot.commit()
    maker_id = maker.id

    def ask():
        async def job(r):
            actor = r.session.get(AdminUser, maker_id)
            r.sync()
            try:
                AdminApprovalService.request(
                    r.session, actor=actor, action_type="setting.change",
                    payload={"key": "refund_approval_threshold", "value": "70000.00"}, reason="twice",
                )
            except AdminApprovalError as exc:
                assert exc.code == "APPROVAL_ALREADY_PENDING"

        return job

    outcomes = race(ask(), ask())
    assert [o.error for o in outcomes] == [None, None]
    from app.db.models.admin_approval import AdminApproval

    assert pg.factory().query(AdminApproval).filter(AdminApproval.requested_by == maker_id).count() == 1
