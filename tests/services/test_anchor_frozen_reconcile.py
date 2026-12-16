"""Anchor freeze follows the user's access state (AML plan Task 5b).

The service is driven with the fake Anchor client, which behaves like the sandbox
(docs/research/anchor-sandbox-freeze-unfreeze.md): idempotent freeze and unfreeze,
a freeze blocks money out and money in, an unknown id is 400 "Invalid Account Id.".
"""

import pytest

from app.core.config import settings
from app.core.security import hash_password
from app.db.models._enums import UserAccessState
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import KycLevel, User
from app.integrations.anchor import factory as anchor_factory
from app.integrations.anchor.fake import FakeAnchorClient
from app.services import anchor_freeze_service as afs
from app.services.admin_approval_service import AdminApprovalService
from app.services.anchor_events import handle_account_freeze_event
from app.services.user_access_service import UserAccessService
from app.workers.tasks import anchor_freeze_tasks as tasks

ACCT = "fake-aml5b-1-anc_acc"
FO = afs.FreezeOutcome


@pytest.fixture
def fake():
    f = FakeAnchorClient()
    f.add_deposit_account(ACCT)
    return f


@pytest.fixture
def alerts(monkeypatch):
    seen = []
    monkeypatch.setattr(afs, "ops_alert", lambda kind, uid, detail="": seen.append((kind, uid)))
    return seen


@pytest.fixture
def notify_off(monkeypatch):
    monkeypatch.setattr("app.services.notification_service._dispatch_safely", lambda *a, **k: None)


def _admin(db, email, role=AdminRole.compliance):
    a = AdminUser(email=email, password_hash=hash_password("pw"), full_name="Comp", role=role)
    db.add(a)
    db.commit()
    return a


@pytest.fixture
def user(db_session):
    u = User(
        email="frz@example.com",
        phone="+2348000000501",
        full_name="Freeze Test",
        password_hash=hash_password("pw"),
        kyc_level=KycLevel.tier_1,
        email_verified=True,
        referral_code="FRZ00001",
    )
    db_session.add(u)
    db_session.commit()
    db_session.add(
        AnchorAccount(user_id=u.id, status=AnchorAccountStatus.active, deposit_account_id=ACCT)
    )
    db_session.commit()
    return u


def _set_state(db, user, state, code="aml_alert"):
    user.access_state = state
    user.access_reason_code = code
    db.commit()


def _acct(db, user) -> AnchorAccount:
    db.expire_all()
    return db.query(AnchorAccount).filter_by(user_id=user.id).one()


# ----- converge ------------------------------------------------------------------


@pytest.mark.parametrize(
    "code,reason",
    [
        ("mule_activity", "FRAUD"),
        ("fraud_suspected", "FRAUD"),
        ("aml_alert", "OTHER"),
        ("sanctions_match", "OTHER"),
    ],
)
async def test_suspend_freezes_at_anchor(db_session, user, fake, alerts, code, reason):
    _set_state(db_session, user, UserAccessState.suspended, code)
    assert await afs.converge(db_session, fake, user.id) is FO.frozen
    assert ACCT in fake.frozen and ACCT in fake.frozen_destination  # out and in
    assert fake.freeze_reasons[ACCT] == reason
    assert fake.frozen[ACCT] == f"aml_{code}"  # description: code only, no note
    assert _acct(db_session, user).compliance_frozen_at is not None
    assert alerts == []


async def test_close_freezes_too(db_session, user, fake, alerts):
    _set_state(db_session, user, UserAccessState.closed, "customer_request")
    assert await afs.converge(db_session, fake, user.id) is FO.frozen
    assert ACCT in fake.frozen


async def test_restrict_does_not_freeze(db_session, user, fake, alerts):
    """A restricted user still receives money (N3): no freeze."""
    _set_state(db_session, user, UserAccessState.restricted)
    assert await afs.converge(db_session, fake, user.id) is FO.unchanged
    assert ACCT not in fake.frozen


async def test_freeze_failure_still_suspends_and_alerts(db_session, user, fake, alerts):
    _set_state(db_session, user, UserAccessState.suspended)
    fake.fail_next(503)
    assert await afs.converge(db_session, fake, user.id) is FO.failed
    db_session.refresh(user)
    assert user.access_state is UserAccessState.suspended  # the stop stands
    acct = _acct(db_session, user)
    assert acct.compliance_frozen_at is None
    assert acct.compliance_freeze_error == "AnchorUnavailable:503"
    assert alerts == [("anchor_freeze_failed", user.id)]
    # A later converge (the reconcile) repairs it and clears the error.
    assert await afs.converge(db_session, fake, user.id) is FO.frozen
    assert _acct(db_session, user).compliance_freeze_error is None


async def test_reactivate_unfreezes(db_session, user, fake, alerts):
    _set_state(db_session, user, UserAccessState.suspended)
    await afs.converge(db_session, fake, user.id)
    _set_state(db_session, user, UserAccessState.active, None)
    assert await afs.converge(db_session, fake, user.id) is FO.unfrozen
    assert ACCT not in fake.frozen and ACCT not in fake.frozen_destination
    assert _acct(db_session, user).compliance_frozen_at is None


async def test_never_lifts_a_freeze_we_did_not_place(db_session, user, fake, alerts):
    """Frozen at Anchor (dashboard, Anchor itself) before we suspended: not claimed,
    so reactivating leaves it frozen; ops is told both times."""
    await fake.freeze_account(ACCT, "anchor_request")
    _set_state(db_session, user, UserAccessState.suspended)
    assert await afs.converge(db_session, fake, user.id) is FO.frozen_elsewhere
    assert _acct(db_session, user).compliance_frozen_at is None
    _set_state(db_session, user, UserAccessState.active, None)
    assert await afs.converge(db_session, fake, user.id) is FO.unchanged
    assert ACCT in fake.frozen
    assert alerts == [("anchor_frozen_elsewhere", user.id)]


async def test_deletion_frozen_account_is_never_touched(db_session, user, fake, alerts):
    acct = _acct(db_session, user)
    acct.status = AnchorAccountStatus.frozen
    db_session.commit()
    _set_state(db_session, user, UserAccessState.suspended)
    assert await afs.converge(db_session, fake, user.id) is FO.deletion_frozen
    assert ACCT not in fake.frozen


async def test_no_deposit_account_is_a_no_op(db_session, user, fake, alerts):
    acct = _acct(db_session, user)
    acct.deposit_account_id = None
    db_session.commit()
    _set_state(db_session, user, UserAccessState.suspended)
    assert await afs.converge(db_session, fake, user.id) is FO.no_account


# ----- reconcile -----------------------------------------------------------------


async def test_reconcile_flags_mismatch(db_session, user, fake, alerts):
    """Someone unfroze a suspended user's account in the Anchor dashboard: alert
    and freeze it again."""
    _set_state(db_session, user, UserAccessState.suspended)
    await afs.converge(db_session, fake, user.id)
    await fake.unfreeze_account(ACCT)  # dashboard
    counts = await tasks.reconcile_impl(db_session, fake)
    assert counts["checked"] == 1 and counts["repaired"] == 1
    assert ACCT in fake.frozen
    assert ("anchor_freeze_mismatch", user.id) in alerts


async def test_reconcile_lifts_our_leftover_freeze(db_session, user, fake, alerts):
    _set_state(db_session, user, UserAccessState.suspended)
    await afs.converge(db_session, fake, user.id)
    _set_state(db_session, user, UserAccessState.active, None)  # the sync was missed
    counts = await tasks.reconcile_impl(db_session, fake)
    assert counts["repaired"] == 1 and ACCT not in fake.frozen


async def test_reconcile_agrees_quietly(db_session, user, fake, alerts):
    _set_state(db_session, user, UserAccessState.suspended)
    await afs.converge(db_session, fake, user.id)
    counts = await tasks.reconcile_impl(db_session, fake)
    assert counts == {"checked": 1, "agreed": 1, "repaired": 0, "failed": 0, "unknown": 0}
    assert alerts == []


async def test_reconcile_retries_a_stored_failure(db_session, user, fake, alerts):
    _set_state(db_session, user, UserAccessState.suspended)
    fake.fail_next(503)
    await afs.converge(db_session, fake, user.id)
    counts = await tasks.reconcile_impl(db_session, fake)
    assert counts["repaired"] == 1 and ACCT in fake.frozen
    assert _acct(db_session, user).compliance_freeze_error is None


async def test_reconcile_skips_active_users_we_never_froze(db_session, user, fake, alerts):
    counts = await tasks.reconcile_impl(db_session, fake)
    assert counts["checked"] == 0


# ----- webhooks ------------------------------------------------------------------


def _event(event_type: str) -> dict:
    return {
        "data": {
            "id": "evt-1",
            "type": event_type,
            "relationships": {"account": {"data": {"id": ACCT, "type": "DepositAccount"}}},
        }
    }


@pytest.mark.parametrize("event_type", ["account.unfrozen", "account.frozen"])
def test_unfrozen_webhook_alerts_not_changes_state(db_session, user, monkeypatch, event_type):
    queued = []
    monkeypatch.setattr(tasks.check_anchor_freeze, "delay", lambda uid: queued.append(uid))
    _set_state(db_session, user, UserAccessState.suspended)
    handle_account_freeze_event(db_session, _event(event_type))
    assert queued == [str(user.id)]
    db_session.refresh(user)
    assert user.access_state is UserAccessState.suspended
    assert _acct(db_session, user).compliance_frozen_at is None


async def test_check_alerts_on_mismatch_and_changes_nothing(db_session, user, fake, alerts):
    _set_state(db_session, user, UserAccessState.suspended)
    assert await afs.check(db_session, fake, user.id) is False
    assert alerts == [("anchor_freeze_mismatch", user.id)]
    assert ACCT not in fake.frozen  # compare only


def test_closed_webhook_always_alerts(db_session, user, monkeypatch, alerts):
    monkeypatch.setattr(tasks.check_anchor_freeze, "delay", lambda uid: None)
    handle_account_freeze_event(db_session, _event("account.closed"))
    assert alerts == [("anchor_account_closed", user.id)]


def test_webhook_for_an_unknown_account_is_ignored(db_session, monkeypatch):
    queued = []
    monkeypatch.setattr(tasks.check_anchor_freeze, "delay", lambda uid: queued.append(uid))
    handle_account_freeze_event(db_session, _event("account.frozen"))
    assert queued == []


# ----- end to end through the access service (eager Celery) -----------------------


@pytest.fixture
def wired(db_session, monkeypatch, fake, alerts, notify_off):
    """The sync task runs inline against the test DB and the fake client."""
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    monkeypatch.setattr(anchor_factory, "_fake_singleton", fake)
    orig_close = db_session.close
    monkeypatch.setattr(db_session, "close", lambda: None)
    monkeypatch.setattr(tasks, "SessionLocal", lambda: db_session)
    yield fake
    db_session.close = orig_close


def test_suspend_then_direct_lift_freezes_then_unfreezes(db_session, user, wired):
    comp = _admin(db_session, "comp5b@example.com")
    UserAccessService.suspend(
        db_session,
        actor=comp,
        user_id=user.id,
        reason_code="customer_request",
        note="paused at request",
    )
    assert ACCT in wired.frozen
    UserAccessService.reactivate(db_session, actor=comp, user_id=user.id, note="resume")
    assert ACCT not in wired.frozen


def test_approved_reactivation_unfreezes(db_session, user, wired):
    comp = _admin(db_session, "comp5b1@example.com")
    comp2 = _admin(db_session, "comp5b2@example.com")
    UserAccessService.suspend(db_session, actor=comp, user_id=user.id, reason_code="mule_activity")
    assert wired.freeze_reasons[ACCT] == "FRAUD"
    a = UserAccessService.request_change(
        db_session,
        actor=comp,
        user_id=user.id,
        action="reactivate",
        note="cleared",
        notify=False,
        notify_off_reason="customer already informed by phone",
        reason="cleared",
    )
    assert ACCT in wired.frozen  # still frozen until a second admin approves
    AdminApprovalService.approve(db_session, approver=comp2, approval_id=a.id)
    assert ACCT not in wired.frozen


def test_restrict_through_the_service_does_not_freeze(db_session, user, wired):
    comp = _admin(db_session, "comp5b3@example.com")
    UserAccessService.restrict(db_session, actor=comp, user_id=user.id, reason_code="aml_alert")
    assert ACCT not in wired.frozen


# ----- ownership races and paging (security review) --------------------------------


async def test_freeze_placed_between_check_and_call_is_not_claimed(db_session, user, fake, alerts):
    """No read-then-freeze window: ownership comes from the freeze call's own answer."""
    real = fake.freeze_account

    async def racing_freeze(acct_id, desc, *, freeze_reason="OTHER"):
        await real(acct_id, "dashboard_hold")  # someone else wins the race
        return await real(acct_id, desc, freeze_reason=freeze_reason)

    fake.freeze_account = racing_freeze
    _set_state(db_session, user, UserAccessState.suspended)
    assert await afs.converge(db_session, fake, user.id) is FO.frozen_elsewhere
    assert _acct(db_session, user).compliance_frozen_at is None
    _set_state(db_session, user, UserAccessState.active, None)
    await afs.converge(db_session, fake, user.id)
    assert fake.frozen[ACCT] == "dashboard_hold"  # never lifted


async def test_refrozen_by_someone_else_is_not_unfrozen(db_session, user, fake, alerts):
    """Ours was lifted in the dashboard, then frozen again for another reason:
    reactivation drops our claim and leaves their freeze."""
    _set_state(db_session, user, UserAccessState.suspended)
    await afs.converge(db_session, fake, user.id)
    await fake.unfreeze_account(ACCT)
    await fake.freeze_account(ACCT, "court_order")
    _set_state(db_session, user, UserAccessState.active, None)
    assert await afs.converge(db_session, fake, user.id) is FO.frozen_elsewhere
    assert fake.frozen[ACCT] == "court_order"
    assert _acct(db_session, user).compliance_frozen_at is None
    assert ("anchor_frozen_elsewhere", user.id) in alerts


async def test_reconcile_pages_through_every_row(db_session, user, fake, alerts, monkeypatch):
    monkeypatch.setattr(tasks, "RECONCILE_BATCH", 1)
    others = []
    for i in range(2):
        acct_id = fake.add_deposit_account(f"fake-aml5b-p{i}-anc_acc")
        u = User(
            email=f"pg{i}@example.com",
            phone=f"+23480000006{i:02d}",
            full_name="Page",
            password_hash=hash_password("pw"),
            kyc_level=KycLevel.tier_1,
            email_verified=True,
            referral_code=f"FRZPG00{i}",
            access_state=UserAccessState.suspended,
            access_reason_code="aml_alert",
        )
        db_session.add(u)
        db_session.commit()
        db_session.add(
            AnchorAccount(
                user_id=u.id, status=AnchorAccountStatus.active, deposit_account_id=acct_id
            )
        )
        db_session.commit()
        others.append(acct_id)
    _set_state(db_session, user, UserAccessState.suspended)
    counts = await tasks.reconcile_impl(db_session, fake)
    assert counts["checked"] == 3 and counts["repaired"] == 3
    assert all(a in fake.frozen for a in [ACCT, *others])


# ----- Opus review fixes ------------------------------------------------------------


async def test_our_freeze_with_a_lost_response_is_reclaimed(db_session, user, fake, alerts):
    """Our earlier freeze landed at Anchor but its response was lost (no claim
    stored). The next converge sees our aml_ description and claims it, so a
    reactivation can still lift it."""
    _set_state(db_session, user, UserAccessState.suspended)
    await fake.freeze_account(ACCT, "aml_aml_alert")  # landed, response lost
    assert await afs.converge(db_session, fake, user.id) is FO.frozen
    assert _acct(db_session, user).compliance_frozen_at is not None
    _set_state(db_session, user, UserAccessState.active, None)
    assert await afs.converge(db_session, fake, user.id) is FO.unfrozen
    assert ACCT not in fake.frozen
    assert alerts == []


async def test_never_unfreezes_after_account_deletion(db_session, user, fake, alerts):
    from datetime import UTC, datetime

    _set_state(db_session, user, UserAccessState.suspended)
    await afs.converge(db_session, fake, user.id)
    user.anonymized_at = datetime.now(UTC)
    _set_state(db_session, user, UserAccessState.active, None)
    assert await afs.converge(db_session, fake, user.id) is FO.deletion_frozen
    assert ACCT in fake.frozen


def test_deletion_freeze_drops_our_claim(db_session, user, wired):
    from datetime import UTC, datetime

    from app.workers.tasks.account_tasks import _freeze_anchor_accounts

    acct = _acct(db_session, user)
    acct.compliance_frozen_at = datetime.now(UTC)
    user.anonymized_at = datetime.now(UTC)
    db_session.commit()
    assert _freeze_anchor_accounts(db_session) == 1
    acct = _acct(db_session, user)
    assert acct.status == AnchorAccountStatus.frozen and acct.compliance_frozen_at is None


async def test_reconcile_survives_one_bad_row(db_session, user, fake, alerts, monkeypatch):
    acct2 = fake.add_deposit_account("fake-aml5b-bad-anc_acc")
    u2 = User(
        email="bad@example.com",
        phone="+2348000000699",
        full_name="Bad",
        password_hash=hash_password("pw"),
        kyc_level=KycLevel.tier_1,
        email_verified=True,
        referral_code="FRZBAD01",
        access_state=UserAccessState.suspended,
        access_reason_code="aml_alert",
    )
    db_session.add(u2)
    db_session.commit()
    db_session.add(
        AnchorAccount(user_id=u2.id, status=AnchorAccountStatus.active, deposit_account_id=acct2)
    )
    db_session.commit()
    _set_state(db_session, user, UserAccessState.suspended)
    real_check = afs.check
    first = min(user.id, u2.id)

    async def flaky(db, client, uid):
        if uid == first:
            raise RuntimeError("boom")
        return await real_check(db, client, uid)

    monkeypatch.setattr(afs, "check", flaky)
    counts = await tasks.reconcile_impl(db_session, fake)
    assert counts["checked"] == 2 and counts["failed"] == 1 and counts["repaired"] == 1
