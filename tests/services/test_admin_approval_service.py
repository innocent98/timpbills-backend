"""Two-person approval (maker-checker), AML plan Task 4, Review Focus 3."""
from datetime import UTC, datetime, timedelta

import secrets

import pyotp
import pytest

from app.core.security import hash_password, verify_password
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_totp import AdminTotp
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.app_setting import AppSetting
from app.services.admin_approval_service import (
    BREAK_GLASS_KEY,
    AdminApprovalError,
    AdminApprovalService,
    payload_hash,
)
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_totp_service import AdminTotpService

KEY = "refund_approval_threshold"
PW = "x" * 16


def _admin(db, email, role):
    a = AdminUser(email=email, password_hash=hash_password("pw"), full_name=email.split("@")[0], role=role)
    db.add(a)
    db.commit()
    return a


@pytest.fixture
def finance(db_session):
    return _admin(db_session, "fin@example.com", AdminRole.finance)


@pytest.fixture
def boss(db_session):
    return _admin(db_session, "boss@example.com", AdminRole.superadmin)


@pytest.fixture
def boss2(db_session):
    return _admin(db_session, "boss2@example.com", AdminRole.superadmin)


@pytest.fixture
def compliance(db_session):
    return _admin(db_session, "comp@example.com", AdminRole.compliance)


@pytest.fixture
def support(db_session):
    return _admin(db_session, "sup@example.com", AdminRole.support)


def _ask(db, maker, value="60000.00", key=KEY, now=None):
    return AdminApprovalService.request(
        db, actor=maker, action_type="setting.change", payload={"key": key, "value": value},
        reason="finance asked for it", now=now,
    )


def _setting(db, key=KEY):
    row = db.get(AppSetting, key)
    return row.value if row else None


def _actions(db):
    return [r.action for r in db.query(AdminAuditLog).order_by(AdminAuditLog.id)]


# ----- the ten plan tests ----------------------------------------------------
def test_requester_cannot_approve_own(db_session, boss):
    # a super admin holds both the request and the approve permission, so the only
    # thing standing between them and their own request is the two-person rule
    a = _ask(db_session, boss)
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.approve(db_session, approver=boss, approval_id=a.id)
    assert ei.value.code == "APPROVAL_SELF_APPROVE" and ei.value.status == 403
    db_session.refresh(a)
    assert a.status == "pending" and _setting(db_session) is None


def test_approve_twice_executes_once(db_session, finance, boss, boss2):
    a = _ask(db_session, finance)
    done = AdminApprovalService.approve(db_session, approver=boss, approval_id=a.id, reason="ok")
    assert done.status == "executed" and done.executed_at is not None and not done.self_approved
    assert _setting(db_session) == "60000.00"
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.approve(db_session, approver=boss2, approval_id=a.id)
    assert ei.value.code == "APPROVAL_NOT_PENDING" and ei.value.details == {"status": "executed"}
    assert _actions(db_session).count("setting.change") == 1
    assert _actions(db_session).count("approval.approved") == 1


def test_expired_request_cannot_be_approved(db_session, finance, boss):
    t0 = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    a = _ask(db_session, finance, now=t0)
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.approve(
            db_session, approver=boss, approval_id=a.id, now=t0 + timedelta(hours=24, seconds=1)
        )
    assert ei.value.code == "APPROVAL_EXPIRED"
    db_session.refresh(a)
    assert a.status == "expired" and _setting(db_session) is None
    assert "approval.expired" in _actions(db_session)
    # still fine one second before the end
    b = _ask(db_session, finance, value="61000.00", now=t0)
    ok = AdminApprovalService.approve(
        db_session, approver=boss, approval_id=b.id, now=t0 + timedelta(hours=23, minutes=59)
    )
    assert ok.status == "executed"


def test_payload_change_requires_new_request(db_session, finance, boss):
    a = _ask(db_session, finance)
    # the same request twice is refused while the first is pending
    with pytest.raises(AdminApprovalError) as ei:
        _ask(db_session, finance)
    assert ei.value.code == "APPROVAL_ALREADY_PENDING"
    # a different value is a different request with its own id and hash
    b = _ask(db_session, finance, value="70000.00")
    assert b.id != a.id and b.payload_hash != a.payload_hash
    # a payload edited in the database after the request is refused at approval
    a.payload = {"key": KEY, "value": "9000000.00"}
    db_session.commit()
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.approve(db_session, approver=boss, approval_id=a.id)
    assert ei.value.code == "APPROVAL_PAYLOAD_CHANGED"
    assert _setting(db_session) is None


def test_approver_needs_permission(db_session, finance, compliance, support):
    a = _ask(db_session, finance)
    for who, perm in ((compliance, "settings.limits.approve"), (support, "settings.limits.approve"),
                      (finance, "settings.limits.approve")):
        with pytest.raises(AdminApprovalError) as ei:
            AdminApprovalService.approve(db_session, approver=who, approval_id=a.id)
        assert ei.value.status == 403 and ei.value.code == "ADMIN_FORBIDDEN"
        assert ei.value.details == {"permission": perm}
    assert _setting(db_session) is None


def test_requester_needs_the_request_permission(db_session, support):
    with pytest.raises(AdminApprovalError) as ei:
        _ask(db_session, support)
    assert ei.value.code == "ADMIN_FORBIDDEN" and ei.value.details == {"permission": "settings.limits.request"}
    assert db_session.query(AdminApproval).count() == 0


def test_break_glass_flagged_and_audited(db_session, boss):
    a = _ask(db_session, boss, value="65000.00")
    done = AdminApprovalService.approve(
        db_session, approver=boss, approval_id=a.id, break_glass=True,
        reason="only super admin exists, urgent refund backlog",
    )
    assert done.self_approved is True and done.status == "executed"
    rows = db_session.query(AdminAuditLog).filter(AdminAuditLog.action == "approval.break_glass").all()
    assert len(rows) == 1 and rows[0].after["self_approved"] is True
    assert rows[0].approval_id == a.id and rows[0].actor_email == boss.email
    assert "approval.approved" not in _actions(db_session)  # the red row replaces the normal one
    assert _setting(db_session) == "65000.00"
    assert AdminAuditService.verify_chain(db_session).ok


def test_break_glass_disabled_blocks_self_approval(db_session, boss):
    db_session.add(AppSetting(key=BREAK_GLASS_KEY, value="false"))
    db_session.commit()
    a = _ask(db_session, boss, value="65000.00")
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.approve(
            db_session, approver=boss, approval_id=a.id, break_glass=True,
            reason="this should not be allowed to pass",
        )
    assert ei.value.code == "BREAK_GLASS_DISABLED"
    db_session.refresh(a)
    assert a.status == "pending" and _setting(db_session) is None


def test_break_glass_needs_permission_reason_and_own_request(db_session, boss, boss2, finance, compliance):
    # permission: finance holds both request and approve for refunds but not break-glass
    r = AdminApprovalService.request(
        db_session, actor=finance, action_type="setting.change",
        payload={"key": "outbound_limit_per_tx_tier0_2", "value": "90000.00"}, reason="finance asked",
    )
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.approve(
            db_session, approver=finance, approval_id=r.id, break_glass=True,
            reason="a long enough written reason here",
        )
    assert ei.value.code == "ADMIN_FORBIDDEN"
    # reason length
    a = _ask(db_session, boss)
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.approve(db_session, approver=boss, approval_id=a.id, break_glass=True, reason="urgent")
    assert ei.value.code == "BREAK_GLASS_REASON_REQUIRED"
    # break-glass on someone else's request is refused, not silently ignored
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.approve(
            db_session, approver=boss2, approval_id=a.id, break_glass=True,
            reason="a long enough written reason here",
        )
    assert ei.value.code == "BREAK_GLASS_NOT_NEEDED"


# ----- more ------------------------------------------------------------------
def test_reject_and_withdraw(db_session, finance, boss, compliance):
    a = _ask(db_session, finance)
    with pytest.raises(AdminApprovalError) as ei:  # compliance cannot decide limits
        AdminApprovalService.reject(db_session, actor=compliance, approval_id=a.id, reason="no way")
    assert ei.value.code == "ADMIN_FORBIDDEN"
    done = AdminApprovalService.reject(db_session, actor=boss, approval_id=a.id, reason="not this quarter")
    assert done.status == "rejected" and done.decision_reason == "not this quarter"
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.approve(db_session, approver=boss, approval_id=a.id)
    assert ei.value.code == "APPROVAL_NOT_PENDING"
    b = _ask(db_session, finance, value="62000.00")
    withdrawn = AdminApprovalService.reject(db_session, actor=finance, approval_id=b.id, reason="changed my mind")
    assert withdrawn.status == "rejected"
    row = db_session.query(AdminAuditLog).filter(AdminAuditLog.approval_id == b.id, AdminAuditLog.action == "approval.rejected").one()
    assert row.after["withdrawn"] is True
    assert _setting(db_session) is None


def test_expire_stale_sweep(db_session, finance):
    t0 = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    old = _ask(db_session, finance, now=t0 - timedelta(hours=30))
    fresh = _ask(db_session, finance, value="61000.00", now=t0)
    assert AdminApprovalService.expire_stale(db_session, now=t0) == 1
    db_session.refresh(old)
    db_session.refresh(fresh)
    assert old.status == "expired" and fresh.status == "pending"
    assert AdminApprovalService.expire_stale(db_session, now=t0) == 0


def test_invalid_setting_value_rejected_at_request(db_session, finance):
    with pytest.raises(AdminApprovalError) as ei:
        _ask(db_session, finance, value="-5")
    assert ei.value.code == "SETTING_INVALID"
    with pytest.raises(AdminApprovalError) as ei:
        _ask(db_session, finance, key="no_such_key")
    assert ei.value.code == "SETTING_UNKNOWN"
    assert db_session.query(AdminApproval).count() == 0


def test_executor_failure_leaves_the_request_pending(db_session, boss, boss2, support):
    ask = AdminApprovalService.request(
        db_session, actor=boss, action_type="admin.role_change",
        payload={"admin_id": str(support.id), "role": "finance"}, reason="moves to finance",
    )
    support.role = AdminRole.compliance  # changed after the request
    db_session.commit()
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.approve(db_session, approver=boss2, approval_id=ask.id)
    assert ei.value.code == "APPROVAL_STALE"
    db_session.refresh(ask)
    assert ask.status == "pending"
    assert db_session.get(AdminUser, support.id).role is AdminRole.compliance


def test_role_change_executes_with_the_approver_as_actor(db_session, boss, boss2, support):
    ask = AdminApprovalService.request(
        db_session, actor=boss, action_type="admin.role_change",
        payload={"admin_id": str(support.id), "role": "finance"}, reason="moves to finance",
    )
    AdminApprovalService.approve(db_session, approver=boss2, approval_id=ask.id)
    assert db_session.get(AdminUser, support.id).role is AdminRole.finance
    row = db_session.query(AdminAuditLog).filter(AdminAuditLog.action == "admin.role_change").one()
    assert row.actor_email == boss2.email and row.approval_id == ask.id


def test_approver_cannot_be_the_target(db_session, boss, boss2):
    ask = AdminApprovalService.request(
        db_session, actor=boss, action_type="admin.role_change",
        payload={"admin_id": str(boss2.id), "role": "compliance"}, reason="demote the second admin",
    )
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.approve(db_session, approver=boss2, approval_id=ask.id)
    assert ei.value.code == "APPROVER_IS_TARGET"


def test_nobody_requests_a_change_to_their_own_role(db_session, boss):
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.request(
            db_session, actor=boss, action_type="admin.role_change",
            payload={"admin_id": str(boss.id), "role": "support"}, reason="demote myself",
        )
    assert ei.value.code == "CANNOT_MODIFY_SELF"


def test_superadmin_creation_stores_a_hash_and_never_shows_it(db_session, boss, boss2):
    ask = AdminApprovalService.request(
        db_session, actor=boss, action_type="admin.create_privileged",
        payload={"email": "New.Super@Example.com", "full_name": "New Super", "role": "superadmin",
                 "password_hash": hash_password(PW)},
        reason="Create super admin new.super@example.com",
    )
    shown = AdminApprovalService.serialize(db_session, ask, boss2)
    assert "password" not in str(shown) and "hash" not in str(shown)
    assert shown["summary"] == {"email": "new.super@example.com", "full_name": "New Super", "role": "superadmin"}
    audit = db_session.query(AdminAuditLog).filter(AdminAuditLog.action == "approval.requested").one()
    assert "password" not in str(audit.after)
    AdminApprovalService.approve(db_session, approver=boss2, approval_id=ask.id)
    created = db_session.query(AdminUser).filter_by(email="new.super@example.com").one()
    assert created.role is AdminRole.superadmin and verify_password(PW, created.password_hash)


def test_reset_2fa_removes_the_enrolment(db_session, boss, boss2, support):
    clock = [1_800_000_000.0 - (1_800_000_000.0 % 30)]
    svc = AdminTotpService(db_session, clock=lambda: clock[0])
    secret = svc.start_enrolment(support)["secret"]
    svc.confirm_enrolment(support, pyotp.TOTP(secret).at(clock[0]))
    assert svc.is_enrolled(support.id)
    ask = AdminApprovalService.request(
        db_session, actor=boss, action_type="admin.reset_2fa",
        payload={"admin_id": str(support.id)}, reason="lost their phone, verified by video call",
    )
    AdminApprovalService.approve(db_session, approver=boss2, approval_id=ask.id)
    assert not svc.is_enrolled(support.id)
    assert db_session.query(AdminTotp).filter_by(admin_id=support.id).count() == 0
    row = db_session.query(AdminAuditLog).filter(AdminAuditLog.action == "admin.2fa_reset").one()
    assert row.approval_id == ask.id and row.actor_email == boss2.email


def test_payload_hash_is_stable_and_action_bound():
    p = {"key": KEY, "value": "1"}
    assert payload_hash("setting.change", p) == payload_hash("setting.change", dict(reversed(list(p.items()))))
    assert payload_hash("setting.change", p) != payload_hash("admin.reset_2fa", p)


def test_expiry_sweep_is_scheduled():
    from app.workers.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["expire-admin-approvals-hourly"]
    assert entry["task"] == "app.workers.tasks.admin_tasks.expire_admin_approvals"


# ----- Opus review follow-ups ------------------------------------------------
def test_every_action_checks_its_approve_permission(db_session, finance, boss, compliance, support):
    """The approve permission is looked up per action; a wrong mapping would let the
    wrong role through (``compliance`` holds none of these)."""
    victim = _admin(db_session, "victim@example.com", AdminRole.support)
    cases = [
        ("refund.large", None),  # created by the refund endpoint, checked in test_admin_settings
        ("admin.role_change", {"admin_id": str(victim.id), "role": "compliance"}),
        ("admin.reset_2fa", {"admin_id": str(victim.id)}),
    ]
    for action, payload in cases:
        if payload is None:
            continue
        a = AdminApprovalService.request(
            db_session, actor=boss, action_type=action, payload=payload, reason="needed for the desk"
        )
        for who in (finance, compliance, support):
            with pytest.raises(AdminApprovalError) as ei:
                AdminApprovalService.approve(db_session, approver=who, approval_id=a.id)
            assert ei.value.code == "ADMIN_FORBIDDEN", (action, who.role)
            assert ei.value.details == {"permission": "admins.approve"}
        assert db_session.get(AdminApproval, a.id).status == "pending"


def test_executor_crash_is_rolled_back_never_stranded_approved(db_session, finance, boss, monkeypatch):
    """No row is ever stranded as ``approved``: a failing executor rolls everything
    back, including the decision, and the request can be approved again."""
    from app.services import admin_approval_actions as actions

    a = _ask(db_session, finance)
    spec = actions.ACTIONS["setting.change"]

    def boom(*args, **kwargs):
        raise RuntimeError("executor failed")

    monkeypatch.setitem(actions.ACTIONS, "setting.change", spec.__class__(**{**spec.__dict__, "execute": boom}))
    with pytest.raises(RuntimeError):
        AdminApprovalService.approve(db_session, approver=boss, approval_id=a.id)
    db_session.expire_all()
    row = db_session.get(AdminApproval, a.id)
    assert row.status == "pending" and row.decided_by is None and row.executed_at is None
    assert "approval.approved" not in _actions(db_session)
    monkeypatch.setitem(actions.ACTIONS, "setting.change", spec)
    done = AdminApprovalService.approve(db_session, approver=boss, approval_id=a.id)
    assert done.status == "executed" and _setting(db_session) == "60000.00"


def test_request_from_a_since_deactivated_admin_cannot_be_approved(db_session, finance, boss):
    a = _ask(db_session, finance)
    finance.is_active = False
    db_session.commit()
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.approve(db_session, approver=boss, approval_id=a.id)
    assert ei.value.code == "APPROVAL_REQUESTER_INVALID"
    assert _setting(db_session) is None


def test_creating_any_approver_role_needs_approval(db_session, boss, boss2):
    """Finance and compliance can approve requests, so creating one is gated too;
    a support account is not (it holds no approve permission)."""
    from app.services.admin_management_service import AdminManagementError, AdminManagementService
    from app.services.admin_permissions import holds_approve_permission

    assert [holds_approve_permission(r) for r in (AdminRole.superadmin, AdminRole.finance,
            AdminRole.compliance, AdminRole.support)] == [True, True, True, False]
    for role in (AdminRole.finance, AdminRole.compliance):
        with pytest.raises(AdminManagementError) as ei:
            AdminManagementService(db_session).create(
                actor=boss, email=f"{role.value}@example.com", full_name="New Person", role=role, password=PW
            )
        assert ei.value.code == "SUPERADMIN_NEEDS_APPROVAL"
    a = AdminApprovalService.request(
        db_session, actor=boss, action_type="admin.create_privileged",
        payload={"email": "newfin@example.com", "full_name": "New Fin", "role": "finance",
                 "password_hash": hash_password(PW)},
        reason="Create finance admin newfin@example.com",
    )
    AdminApprovalService.approve(db_session, approver=boss2, approval_id=a.id)
    assert db_session.query(AdminUser).filter_by(email="newfin@example.com").one().role is AdminRole.finance
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.request(
            db_session, actor=boss, action_type="admin.create_privileged",
            payload={"email": "newsup@example.com", "full_name": "New Sup", "role": "support",
                     "password_hash": hash_password(PW)},
            reason="Create support admin newsup@example.com",
        )
    assert ei.value.code == "APPROVAL_PAYLOAD_INVALID"


def test_a_failure_after_the_executors_own_commit_does_not_strand_the_row(db_session, finance, boss, monkeypatch):
    """The refund and admin executors commit internally. The decision must ride on
    that same commit, so a failure afterwards cannot leave the row at ``approved``."""
    from app.services import admin_approval_actions as actions

    a = _ask(db_session, finance)
    spec = actions.ACTIONS["setting.change"]
    real_commit = db_session.commit
    calls = {"n": 0}

    def commit_once_then_fail():
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("connection lost after the executor committed")
        real_commit()

    def executor_that_commits(db, approval, approver, ctx):
        spec.execute(db, approval, approver, ctx)
        db.commit()

    monkeypatch.setitem(
        actions.ACTIONS, "setting.change", spec.__class__(**{**spec.__dict__, "execute": executor_that_commits})
    )
    monkeypatch.setattr(db_session, "commit", commit_once_then_fail)
    with pytest.raises(RuntimeError):
        AdminApprovalService.approve(db_session, approver=boss, approval_id=a.id)
    monkeypatch.undo()
    db_session.expire_all()
    assert db_session.get(AdminApproval, a.id).status == "executed"
    assert _setting(db_session) == "60000.00"


# ----- admin.create_privileged dedupe (password hash is salted per call) --------
def _ask_create(db, actor, email="dup.super@example.com", name="Dup Super", role="superadmin"):
    return AdminApprovalService.request(
        db, actor=actor, action_type="admin.create_privileged",
        payload={"email": email, "full_name": name, "role": role,
                 "password_hash": hash_password(secrets.token_urlsafe(16))},
        reason=f"Create {role} admin {email.lower()}",
    )


def test_second_create_request_for_the_same_email_is_already_pending(db_session, boss):
    _ask_create(db_session, boss)
    for email, name, role in [
        ("dup.super@example.com", "Dup Super", "superadmin"),  # identical, new salt
        ("Dup.Super@Example.COM", "Dup Super", "superadmin"),  # different case
        ("dup.super@example.com", "Another Name", "finance"),  # same email, other fields
    ]:
        with pytest.raises(AdminApprovalError) as ei:
            _ask_create(db_session, boss, email=email, name=name, role=role)
        assert ei.value.code == "APPROVAL_ALREADY_PENDING" and ei.value.status == 409
    assert db_session.query(AdminApproval).filter_by(status="pending").count() == 1


def test_create_request_allowed_again_after_reject_or_withdraw(db_session, boss, boss2):
    first = _ask_create(db_session, boss)
    AdminApprovalService.reject(db_session, actor=boss2, approval_id=first.id, reason="wrong person")
    second = _ask_create(db_session, boss)
    AdminApprovalService.reject(db_session, actor=boss, approval_id=second.id, reason="withdrawn by me")
    third = _ask_create(db_session, boss)
    assert third.status == "pending"


def test_create_dedupe_keeps_only_a_hash_in_the_payload(db_session, boss):
    ask = _ask_create(db_session, boss)
    assert set(ask.payload) == {"email", "full_name", "role", "password_hash"}
    assert ask.payload["password_hash"].startswith("$argon2")  # a hash only, as before
    assert ask.payload_hash == payload_hash(
        "admin.create_privileged",
        {"email": "dup.super@example.com", "full_name": "Dup Super", "role": "superadmin"},
    )  # the salted hash is left out; email, name and role are still covered


def test_two_different_emails_are_two_requests(db_session, boss):
    _ask_create(db_session, boss, email="one.super@example.com")
    _ask_create(db_session, boss, email="two.super@example.com")
    assert db_session.query(AdminApproval).filter_by(status="pending").count() == 2


def test_create_tamper_check_still_covers_role(db_session, boss, boss2):
    ask = _ask_create(db_session, boss, role="finance")
    ask.payload = {**ask.payload, "role": "superadmin"}
    db_session.commit()
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.approve(db_session, approver=boss2, approval_id=ask.id)
    assert ei.value.code == "APPROVAL_PAYLOAD_CHANGED"


def test_a_create_asked_before_the_fix_is_still_approvable(db_session, boss, boss2):
    """Rows stored before ``unhashed_fields`` hashed the whole payload."""
    ask = _ask_create(db_session, boss, email="old.row@example.com")
    ask.payload_hash = payload_hash("admin.create_privileged", ask.payload)  # old style
    db_session.commit()
    done = AdminApprovalService.approve(db_session, approver=boss2, approval_id=ask.id)
    assert done.status == "executed"
    assert db_session.query(AdminUser).filter_by(email="old.row@example.com").count() == 1
