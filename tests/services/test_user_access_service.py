"""User access states (AML plan Task 5a, Review Focus 2)."""
import re
from decimal import Decimal
from pathlib import Path

import pytest

from app.core.security import hash_password
from app.db.models._enums import SpendLockReason, UserAccessState
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.biometric_key import BiometricKey
from app.db.models.user import KycLevel, User
from app.db.models.user_access_event import UserAccessEvent
from app.db.models.wallet import Wallet
from app.services import user_access_service as uas_mod
from app.services.account_deletion_service import AccountDeletionService
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.admin_audit_service import AdminAuditService
from app.services.notification_service import ACCESS_COPY, NotificationEvent
from app.services.user_access_errors import (
    ACCOUNT_RESTRICTED_MESSAGE,
    ACCOUNT_SUSPENDED_MESSAGE,
    AccountSuspended,
)
from app.services.user_access_service import UserAccessError, UserAccessService
from app.services.wallet_service import AccountRestricted, WalletService, WalletSpendLocked

S, R, SU, C = (UserAccessState.active, UserAccessState.restricted,
               UserAccessState.suspended, UserAccessState.closed)


def _admin(db, email, role):
    a = AdminUser(email=email, password_hash=hash_password("pw"), full_name=email[:4], role=role)
    db.add(a)
    db.commit()
    return a


@pytest.fixture
def comp(db_session):
    return _admin(db_session, "comp@example.com", AdminRole.compliance)


@pytest.fixture
def comp2(db_session):
    return _admin(db_session, "comp2@example.com", AdminRole.compliance)


@pytest.fixture
def boss(db_session):
    return _admin(db_session, "boss@example.com", AdminRole.superadmin)


@pytest.fixture
def user(db_session):
    u = User(email="u@example.com", phone="+2348000000001", full_name="Test User",
             password_hash=hash_password("pw"), kyc_level=KycLevel.tier_1, email_verified=True)
    db_session.add(u)
    db_session.commit()
    return u


@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "app.services.notification_service._dispatch_safely",
        lambda uid, email, event, ctx: calls.append((uid, email, event)),
    )
    return calls


def _wallet(db, user, balance="10000.00", cap="50000.00", lock=None):
    w = Wallet(user_id=user.id, balance=Decimal(balance), balance_cap=Decimal(cap),
               spend_locked=lock is not None, spend_locked_reason=lock)
    db.add(w)
    db.commit()
    return w


def _restrict(db, actor, user, code="aml_alert", **kw):
    return UserAccessService.restrict(db, actor=actor, user_id=user.id, reason_code=code, **kw)


def _suspend(db, actor, user, code="aml_alert", **kw):
    return UserAccessService.suspend(db, actor=actor, user_id=user.id, reason_code=code, **kw)


# ----- money out ---------------------------------------------------------------
def test_restrict_blocks_money_out_and_records(db_session, comp, user, sent):
    ev = _restrict(db_session, comp, user, note="pattern seen")
    db_session.refresh(user)
    assert user.access_state is R and user.access_reason_code == "aml_alert"
    assert user.access_changed_by == comp.id
    assert ev.from_state is S and ev.to_state is R and ev.actor_admin_id == comp.id
    with pytest.raises(AccountRestricted):
        WalletService(db=db_session).raise_if_spend_locked(user_id=user.id)
    row = db_session.query(AdminAuditLog).filter(AdminAuditLog.action == "user.restrict").one()
    assert row.target_id == str(user.id)
    assert row.after["access_state"] == "restricted"
    assert sent == [(user.id, user.email, NotificationEvent.account_restricted)]


def test_restricted_user_still_receives_inbound(db_session, comp, user, sent):
    _wallet(db_session, user)
    _restrict(db_session, comp, user)
    WalletService(db=db_session).credit(user_id=user.id, amount=Decimal("500.00"))
    db_session.expire_all()
    assert db_session.query(Wallet).filter_by(user_id=user.id).one().balance == Decimal("10500.00")


def test_over_cap_lock_survives_compliance_unlock(db_session, boss, user, sent):
    _wallet(db_session, user, balance="80000.00", lock=SpendLockReason.over_cap)
    _restrict(db_session, boss, user, code="customer_request")
    UserAccessService.reactivate(db_session, actor=boss, user_id=user.id, note="customer called")
    db_session.expire_all()
    w = db_session.query(Wallet).filter_by(user_id=user.id).one()
    assert w.spend_locked and w.spend_locked_reason is SpendLockReason.over_cap
    with pytest.raises(WalletSpendLocked) as ei:
        WalletService(db=db_session).raise_if_spend_locked(user_id=user.id)
    assert not isinstance(ei.value, AccountRestricted)


def test_unlock_restores_over_cap_when_balance_still_high(db_session, boss, user, sent):
    # The access state is never written into the wallet lock, so a lift leaves a
    # still-due over_cap lock exactly as it was, and none appears when not due.
    _wallet(db_session, user, balance="80000.00", lock=SpendLockReason.over_cap)
    _suspend(db_session, boss, user, code="kyc_failure")
    UserAccessService.reactivate(db_session, actor=boss, user_id=user.id, note="docs received")
    db_session.expire_all()
    assert db_session.query(Wallet).filter_by(user_id=user.id).one().spend_locked_reason is (
        SpendLockReason.over_cap
    )


def test_kyc_upgrade_does_not_clear_compliance_lock(db_session, comp, user, sent):
    _wallet(db_session, user, balance="80000.00", lock=SpendLockReason.over_cap)
    _restrict(db_session, comp, user)
    user.kyc_level = KycLevel.tier_3
    db_session.commit()
    assert WalletService(db=db_session).clear_spend_lock_if_within_cap(user_id=user.id) is True
    with pytest.raises(AccountRestricted):
        WalletService(db=db_session).raise_if_spend_locked(user_id=user.id)


# ----- suspend ---------------------------------------------------------------
def test_suspended_tokens_revoked_immediately(db_session, comp, user, sent):
    db_session.add(BiometricKey(user_id=user.id, public_key="p", device_id="d", platform="ios"))
    db_session.commit()
    _suspend(db_session, comp, user)
    db_session.refresh(user)
    assert user.access_state is SU and user.tokens_revoked_at is not None
    assert db_session.query(BiometricKey).filter_by(user_id=user.id).count() == 0
    assert sent[-1][2] is NotificationEvent.account_suspended


def test_transitions(db_session, comp, user, sent):
    _suspend(db_session, comp, user)
    with pytest.raises(UserAccessError) as ei:
        _restrict(db_session, comp, user)  # a partial lift goes through reactivate
    assert ei.value.code == "ACCESS_TRANSITION_NOT_ALLOWED" and ei.value.status == 409
    with pytest.raises(UserAccessError):
        _suspend(db_session, comp, user)


def test_reason_and_note_rules(db_session, comp, user, sent):
    with pytest.raises(UserAccessError) as ei:
        _restrict(db_session, comp, user, code="because")
    assert ei.value.code == "ACCESS_REASON_INVALID"
    with pytest.raises(UserAccessError) as ei:
        _restrict(db_session, comp, user, code="other")
    assert ei.value.code == "ACCESS_NOTE_REQUIRED"
    db_session.refresh(user)
    assert user.access_state is S and sent == []


def test_notify_false_requires_reason(db_session, comp, user, sent):
    with pytest.raises(UserAccessError) as ei:
        _restrict(db_session, comp, user, notify=False)
    assert ei.value.code == "NOTIFY_OFF_REASON_REQUIRED"
    _restrict(db_session, comp, user, notify=False,
              notify_off_reason="law enforcement asked for silence")
    ev = db_session.query(UserAccessEvent).one()
    assert ev.notify is False and ev.notify_off_reason.startswith("law enforcement")
    assert sent == []


def test_audit_failure_rolls_back_the_change(db_session, comp, user, sent, monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("audit down")

    monkeypatch.setattr(AdminAuditService, "record", staticmethod(_boom))
    with pytest.raises(RuntimeError):
        _suspend(db_session, comp, user)
    db_session.expire_all()
    u = db_session.get(User, user.id)
    assert u.access_state is S and u.tokens_revoked_at is None
    assert db_session.query(UserAccessEvent).count() == 0 and sent == []


# ----- lifting ---------------------------------------------------------------
def test_reactivate_direct_for_non_aml_reason(db_session, comp, user, sent):
    _restrict(db_session, comp, user, code="customer_request")
    UserAccessService.reactivate(db_session, actor=comp, user_id=user.id, note="resolved")
    db_session.refresh(user)
    assert user.access_state is S and user.access_reason_code is None
    assert sent[-1][2] is NotificationEvent.account_reactivated


def test_reactivate_after_aml_needs_approval(db_session, comp, comp2, user, sent):
    _suspend(db_session, comp, user)
    with pytest.raises(UserAccessError) as ei:
        UserAccessService.reactivate(db_session, actor=comp, user_id=user.id, note="cleared")
    assert ei.value.code == "REACTIVATION_NEEDS_APPROVAL"
    a = UserAccessService.request_change(
        db_session, actor=comp, user_id=user.id, action="reactivate", note="case closed",
        notify=True, notify_off_reason=None, reason="case closed",
    )
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.approve(db_session, approver=comp, approval_id=a.id)
    assert ei.value.code == "APPROVAL_SELF_APPROVE"
    db_session.refresh(user)
    assert user.access_state is SU
    AdminApprovalService.approve(db_session, approver=comp2, approval_id=a.id)
    db_session.refresh(user)
    assert user.access_state is S
    ev = db_session.query(UserAccessEvent).order_by(UserAccessEvent.created_at.desc()).first()
    assert ev.approval_id == a.id and ev.actor_admin_id == comp2.id
    # the reactivation notice goes out only after the approval committed
    assert sent[-1][2] is NotificationEvent.account_reactivated


def test_stale_reactivation_request_refused(db_session, comp, comp2, user, sent):
    _restrict(db_session, comp, user)
    a = UserAccessService.request_change(
        db_session, actor=comp, user_id=user.id, action="reactivate", note="cleared",
        notify=True, notify_off_reason=None, reason="cleared",
    )
    _suspend(db_session, comp, user, code="mule_activity")  # state moved on
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.approve(db_session, approver=comp2, approval_id=a.id)
    assert ei.value.code == "APPROVAL_STALE"
    db_session.refresh(user)
    assert user.access_state is SU


def test_close_needs_approval_and_is_terminal(db_session, comp, comp2, user, sent):
    a = UserAccessService.request_change(
        db_session, actor=comp, user_id=user.id, action="close", note="customer asked",
        notify=True, notify_off_reason=None, reason="customer asked", close_reason="mule_activity",
    )
    db_session.refresh(user)
    assert user.access_state is S
    summary = AdminApprovalService.serialize(db_session, a, comp2)["summary"]
    assert summary["close_reason"] == "mule_activity"
    AdminApprovalService.approve(db_session, approver=comp2, approval_id=a.id)
    db_session.refresh(user)
    assert user.access_state is C and user.tokens_revoked_at is not None
    # The close records why it closed, not a default.
    last = (db_session.query(UserAccessEvent).filter_by(user_id=user.id)
            .order_by(UserAccessEvent.created_at.desc()).first())
    assert last.to_state is C and last.reason_code == "mule_activity"
    assert user.access_reason_code == "mule_activity"
    with pytest.raises(UserAccessError):
        UserAccessService.reactivate(db_session, actor=comp, user_id=user.id, note="oops")
    with pytest.raises(AdminApprovalError):
        UserAccessService.request_change(
            db_session, actor=comp, user_id=user.id, action="reactivate", note="oops",
            notify=True, notify_off_reason=None, reason="oops",
        )


def test_finance_sees_user_approvals_redacted(db_session, comp, user, sent):
    fin = _admin(db_session, "fin@example.com", AdminRole.finance)
    _suspend(db_session, comp, user)
    a = UserAccessService.request_change(
        db_session, actor=comp, user_id=user.id, action="reactivate", note="mule ring cleared",
        notify=True, notify_off_reason=None, reason="mule ring cleared",
    )
    as_fin = AdminApprovalService.serialize(db_session, a, fin)
    assert as_fin["redacted"] is True and as_fin["summary"] is None and as_fin["reason"] is None
    as_comp = AdminApprovalService.serialize(db_session, a, comp)
    assert as_comp["redacted"] is False and as_comp["summary"]["reason_code"] == "aml_alert"


# ----- deletion --------------------------------------------------------------
def test_cancel_deletion_does_not_reactivate_suspended(db_session, comp, user, sent):
    from datetime import UTC, datetime

    user.is_active, user.deleted_at = False, datetime.now(UTC)
    db_session.commit()
    _suspend(db_session, comp, user)
    AccountDeletionService(db=db_session, token_store=None).cancel_deletion(user=user)
    db_session.refresh(user)
    assert user.is_active is True and user.access_state is SU


@pytest.mark.asyncio
async def test_deletion_refused_when_not_active(db_session, comp, user, sent):
    svc = AccountDeletionService(db=db_session, token_store=None)
    _restrict(db_session, comp, user)
    with pytest.raises(ValueError, match="ACCOUNT_RESTRICTED"):
        await svc.request_deletion(user=user)
    _suspend(db_session, comp, user)
    with pytest.raises(AccountSuspended):
        await svc.request_deletion(user=user)
    db_session.refresh(user)
    assert user.deleted_at is None


# ----- wording ---------------------------------------------------------------
_FORBIDDEN = re.compile(
    r"\b(aml|alert|case|str|suspicio\w*|investigat\w*|review\w*|fraud\w*|launder\w*|"
    r"compliance|sanction\w*|mule)\b|[–—]",
    re.IGNORECASE,
)


def test_customer_response_has_no_aml_words():
    texts = [ACCOUNT_SUSPENDED_MESSAGE, ACCOUNT_RESTRICTED_MESSAGE]
    for title, body in ACCESS_COPY.values():
        texts += [title, body]
    tdir = Path("app/integrations/email/templates/files")
    for name in ("account_restricted", "account_suspended", "account_reactivated"):
        for ext in ("txt", "html"):
            texts.append((tdir / f"{name}.{ext}").read_text())
    for t in texts:
        assert not _FORBIDDEN.search(t), t


def test_direct_lift_reasons_are_a_closed_list():
    assert uas_mod.DIRECT_LIFT_REASONS == {"kyc_failure", "customer_request"}
    assert "other" not in uas_mod.DIRECT_LIFT_REASONS


def test_approval_need_is_sticky_until_active_again(db_session, comp, comp2, user, sent):
    """Security review: re-suspending an AML-restricted user with a non-AML reason
    must not open a one-person lift."""
    _restrict(db_session, comp, user, code="aml_alert")
    _suspend(db_session, comp, user, code="customer_request")
    with pytest.raises(UserAccessError) as ei:
        UserAccessService.reactivate(db_session, actor=comp, user_id=user.id, note="laundered")
    assert ei.value.code == "REACTIVATION_NEEDS_APPROVAL"
    a = UserAccessService.request_change(
        db_session, actor=comp, user_id=user.id, action="reactivate", note="cleared",
        notify=True, notify_off_reason=None, reason="cleared",
    )
    AdminApprovalService.approve(db_session, approver=comp2, approval_id=a.id)
    # a fresh, non-AML stretch after being active again lifts directly
    _restrict(db_session, comp, user, code="customer_request")
    UserAccessService.reactivate(db_session, actor=comp, user_id=user.id, note="resumed")
    db_session.refresh(user)
    assert user.access_state is S


def test_close_needs_a_listed_reason(db_session, comp, user, sent):
    with pytest.raises(AdminApprovalError) as ei:
        UserAccessService.request_change(
            db_session, actor=comp, user_id=user.id, action="close", note="customer asked",
            notify=True, notify_off_reason=None, reason="customer asked", close_reason="nope",
        )
    assert ei.value.code == "INVALID_REASON_CODE"


@pytest.mark.parametrize("action", ["reactivate", "close"])
def test_superadmin_cannot_break_glass_own_lift_or_close(db_session, boss, user, sent, action):
    """Two people always decide a lift or a close, even for a superadmin."""
    _suspend(db_session, boss, user)
    a = UserAccessService.request_change(
        db_session, actor=boss, user_id=user.id, action=action, note="cleared it",
        notify=True, notify_off_reason=None, reason="cleared it",
        close_reason="aml_alert" if action == "close" else None,
    )
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.approve(
            db_session, approver=boss, approval_id=a.id, break_glass=True,
            reason="urgent self approval needed now",
        )
    assert ei.value.code == "BREAK_GLASS_NOT_ALLOWED"
    db_session.refresh(user)
    assert user.access_state is SU
